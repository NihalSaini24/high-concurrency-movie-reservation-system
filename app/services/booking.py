"""
Booking workflow:  hold seats -> confirm (after payment) | cancel | expire.

All seat state transitions happen inside `locker.guard(...)` + one DB transaction, and the
guard is only released after commit, so no two requests can ever observe the same seat
as available and both claim it.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.errors import DomainError, Forbidden, HoldExpired, InvalidState, NotFound, SeatsUnavailable
from app.locking import SeatLocker
from app.models import Booking, BookingStatus, Seat, SeatStatus, Show, ShowSeat


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BookingService:
    def __init__(self, session: AsyncSession, locker: SeatLocker, settings: Settings) -> None:
        self.session = session
        self.locker = locker
        self.settings = settings

    # ------------------------------------------------------------------ hold
    async def hold_seats(
        self,
        *,
        show_id: int,
        user_id: str,
        seat_ids: Sequence[int],
        idempotency_key: str | None = None,
    ) -> tuple[Booking, bool]:
        """Returns (booking, created). created=False means an idempotent replay."""
        seat_ids = sorted(set(seat_ids))
        if not seat_ids:
            raise DomainError("At least one seat is required")
        if len(seat_ids) > self.settings.max_seats_per_booking:
            raise DomainError(f"At most {self.settings.max_seats_per_booking} seats per booking")

        if idempotency_key and (existing := await self._find_idempotent(user_id, idempotency_key)):
            return existing, False

        try:
            async with self.locker.guard(show_id, seat_ids):
                async with self.session.begin():
                    show = await self.session.get(Show, show_id)
                    if show is None:
                        raise NotFound(f"Show {show_id} not found")
                    now = utcnow()
                    if show.starts_at <= now:
                        raise InvalidState("Show has already started")

                    rows = await self.locker.fetch_seats(self.session, show_id, seat_ids)
                    if len(rows) != len(seat_ids):
                        missing = sorted(set(seat_ids) - {r.seat_id for r in rows})
                        raise NotFound("Seats do not exist for this show", seat_ids=missing)

                    taken = [r.seat_id for r in rows if not r.is_available(now)]
                    if taken:
                        raise SeatsUnavailable("Some seats are no longer available", seat_ids=taken)

                    expires_at = now + timedelta(seconds=self.settings.hold_ttl_seconds)
                    booking = Booking(
                        id=uuid.uuid4(),
                        show_id=show_id,
                        user_id=user_id,
                        seat_ids=seat_ids,
                        status=BookingStatus.PENDING,
                        total_cents=show.price_cents * len(seat_ids),
                        expires_at=expires_at,
                        idempotency_key=idempotency_key,
                    )
                    self.session.add(booking)
                    await self.session.flush()  # booking row must exist before FK references it

                    for row in rows:
                        row.status = SeatStatus.HELD
                        row.booking_id = booking.id
                        row.held_until = expires_at
                    # commit -> row locks released (pessimistic); then guard exit releases Redis locks
        except (IntegrityError, SeatsUnavailable):
            # Two concurrent retries with the same idempotency key: either the unique
            # constraint fired, or the loser saw the winner's freshly held seats. Either
            # way, return the winner's booking instead of an error.
            if idempotency_key and (existing := await self._find_idempotent(user_id, idempotency_key)):
                return existing, False
            raise
        return booking, True

    # -------------------------------------------------------------- book now
    async def book(
        self,
        *,
        show_id: int,
        user_id: str,
        seat_ids: Sequence[int],
        idempotency_key: str | None = None,
    ) -> tuple[Booking, bool]:
        """
        One-step booking: hold + confirm. Safe because once the hold commits, the seats
        belong to this booking and nobody else can take them before the confirm.
        """
        booking, created = await self.hold_seats(
            show_id=show_id, user_id=user_id, seat_ids=seat_ids, idempotency_key=idempotency_key
        )
        if booking.status == BookingStatus.PENDING:
            booking = await self.confirm(booking.id, user_id)
        return booking, created

    # --------------------------------------------------------------- confirm
    async def confirm(self, booking_id: uuid.UUID, user_id: str) -> Booking:
        booking = await self._load_owned(booking_id, user_id)
        expired = False

        async with self.locker.guard(booking.show_id, booking.seat_ids):
            async with self.session.begin():
                # Lock order matters: seats FIRST, then re-read the booking. Reading the
                # booking before blocking on the seat locks would act on a stale status.
                rows = await self.locker.fetch_seats(self.session, booking.show_id, booking.seat_ids)
                booking = await self._reload_for_update(booking_id)
                if booking.status == BookingStatus.CONFIRMED:
                    return booking  # idempotent
                if booking.status != BookingStatus.PENDING:
                    raise InvalidState(f"Booking is {booking.status.value}")

                now = utcnow()
                still_ours = [
                    r for r in rows
                    if r.booking_id == booking.id and r.status == SeatStatus.HELD and r.held_until > now
                ]
                if booking.expires_at <= now or len(still_ours) != len(booking.seat_ids):
                    # Hold lapsed (and seats may already belong to someone else). Release
                    # whatever we still own and mark the booking expired - committed, not rolled back.
                    self._release(r for r in rows if r.booking_id == booking.id)
                    booking.status = BookingStatus.EXPIRED
                    expired = True
                else:
                    # A real system would capture payment here (or before, with an
                    # authorisation that is voided on failure).
                    for row in still_ours:
                        row.status = SeatStatus.BOOKED
                        row.held_until = None
                    booking.status = BookingStatus.CONFIRMED

        if expired:
            raise HoldExpired("Seat hold expired, please select seats again")
        return booking

    # ---------------------------------------------------------------- cancel
    async def cancel(self, booking_id: uuid.UUID, user_id: str) -> Booking:
        booking = await self._load_owned(booking_id, user_id)

        async with self.locker.guard(booking.show_id, booking.seat_ids):
            async with self.session.begin():
                rows = await self.locker.fetch_seats(self.session, booking.show_id, booking.seat_ids)
                booking = await self._reload_for_update(booking_id)
                if booking.status in (BookingStatus.CANCELLED, BookingStatus.EXPIRED):
                    return booking  # idempotent
                self._release(r for r in rows if r.booking_id == booking.id)
                booking.status = BookingStatus.CANCELLED
        return booking

    # ------------------------------------------------------------------ reads
    async def get_booking(self, booking_id: uuid.UUID, user_id: str) -> Booking:
        return await self._load_owned(booking_id, user_id)

    async def seat_map(self, show_id: int) -> list[tuple[ShowSeat, Seat, bool]]:
        # Plain MVCC read: never blocks, never blocked by bookings in flight.
        async with self.session.begin():
            if await self.session.get(Show, show_id) is None:
                raise NotFound(f"Show {show_id} not found")
            result = await self.session.execute(
                select(ShowSeat, Seat)
                .join(Seat, Seat.id == ShowSeat.seat_id)
                .where(ShowSeat.show_id == show_id)
                .order_by(Seat.row_label, Seat.number)
            )
            now = utcnow()
            return [(ss, seat, ss.is_available(now)) for ss, seat in result]

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _release(rows) -> None:
        for row in rows:
            row.status = SeatStatus.AVAILABLE
            row.booking_id = None
            row.held_until = None

    async def _reload_for_update(self, booking_id: uuid.UUID) -> Booking:
        # Row lock on the booking also serialises against the sweeper's bulk expiry UPDATE.
        result = await self.session.execute(
            select(Booking)
            .where(Booking.id == booking_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one()

    async def _load_owned(self, booking_id: uuid.UUID, user_id: str) -> Booking:
        async with self.session.begin():
            booking = await self.session.get(Booking, booking_id)
        if booking is None:
            raise NotFound("Booking not found")
        if booking.user_id != user_id:
            raise Forbidden("Booking belongs to another user")
        return booking

    async def _find_idempotent(self, user_id: str, key: str) -> Booking | None:
        async with self.session.begin():
            result = await self.session.execute(
                select(Booking).where(Booking.user_id == user_id, Booking.idempotency_key == key)
            )
            return result.scalar_one_or_none()


async def sweep_expired_holds(session: AsyncSession) -> int:
    """
    Release seats whose hold expired. Pure housekeeping - correctness never depends on it,
    because expired holds are already treated as available. Each UPDATE re-checks its WHERE
    clause against the latest committed row under READ COMMITTED, so it can't clobber a
    seat that was confirmed/re-held concurrently; bumping `version` invalidates any
    in-flight optimistic writer (Redis strategy).
    """
    now = utcnow()
    async with session.begin():
        released = await session.execute(
            update(ShowSeat)
            .where(ShowSeat.status == SeatStatus.HELD, ShowSeat.held_until <= now)
            .values(status=SeatStatus.AVAILABLE, booking_id=None, held_until=None, version=ShowSeat.version + 1)
            .execution_options(synchronize_session=False)
        )
        await session.execute(
            update(Booking)
            .where(Booking.status == BookingStatus.PENDING, Booking.expires_at <= now)
            .values(status=BookingStatus.EXPIRED)
            .execution_options(synchronize_session=False)
        )
    return released.rowcount
