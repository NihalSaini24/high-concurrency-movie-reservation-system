import asyncio
import string
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, insert, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.errors import DomainError, NotFound
from app.models import Booking, Movie, Screen, Seat, SeatStatus, Show, ShowSeat
from app.schemas import (
    BookingOut,
    HoldRequest,
    MovieIn,
    MovieOut,
    ScreenIn,
    ScreenOut,
    SeatOut,
    ShowIn,
    ShowListing,
    ShowOut,
)
from app.services.booking import BookingService, utcnow

router = APIRouter()


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        yield session


def get_service(request: Request, session: Annotated[AsyncSession, Depends(get_session)]) -> BookingService:
    return BookingService(session, request.app.state.locker, request.app.state.settings)


# Stand-in for real authentication (JWT etc.): the caller identifies itself via header.
UserId = Annotated[str, Header(alias="X-User-Id", min_length=1, max_length=64)]
Session = Annotated[AsyncSession, Depends(get_session)]
Service = Annotated[BookingService, Depends(get_service)]


# ----------------------------------------------------------------- catalogue / admin
@router.post("/movies", response_model=MovieOut, status_code=201, tags=["admin"])
async def create_movie(body: MovieIn, session: Session):
    async with session.begin():
        movie = Movie(**body.model_dump())
        session.add(movie)
    return movie


@router.post("/screens", response_model=ScreenOut, status_code=201, tags=["admin"])
async def create_screen(body: ScreenIn, session: Session):
    async with session.begin():
        screen = Screen(name=body.name)
        session.add(screen)
        await session.flush()
        await session.execute(
            insert(Seat),
            [
                {"screen_id": screen.id, "row_label": string.ascii_uppercase[r], "number": n}
                for r in range(body.rows)
                for n in range(1, body.seats_per_row + 1)
            ],
        )
    return ScreenOut(id=screen.id, name=screen.name, seat_count=body.rows * body.seats_per_row)


@router.post("/shows", response_model=ShowOut, status_code=201, tags=["admin"])
async def create_show(body: ShowIn, session: Session):
    async with session.begin():
        if await session.get(Movie, body.movie_id) is None:
            raise NotFound("Movie not found")
        if await session.get(Screen, body.screen_id) is None:
            raise NotFound("Screen not found")
        show = Show(**body.model_dump())
        session.add(show)
        await session.flush()
        # Materialise one inventory row per seat: this is what gets locked during booking.
        seat_ids = (await session.execute(select(Seat.id).where(Seat.screen_id == body.screen_id))).scalars()
        await session.execute(insert(ShowSeat), [{"show_id": show.id, "seat_id": sid} for sid in seat_ids])
    return show


# ----------------------------------------------------------------------- booking
@router.get("/shows/{show_id}/seats", response_model=list[SeatOut], tags=["booking"])
async def seat_map(show_id: int, service: Service):
    return [
        SeatOut(seat_id=ss.seat_id, row=seat.row_label, number=seat.number, status=ss.status, available=available)
        for ss, seat, available in await service.seat_map(show_id)
    ]


async def with_seat_labels(session: AsyncSession, bookings: list[Booking]) -> list[BookingOut]:
    """Attach human-readable seat labels (e.g. "A5") to bookings."""
    seat_ids = {sid for b in bookings for sid in b.seat_ids}
    labels: dict[int, str] = {}
    if seat_ids:
        async with session.begin():
            rows = await session.execute(select(Seat.id, Seat.row_label, Seat.number).where(Seat.id.in_(seat_ids)))
            labels = {sid: f"{row}{num}" for sid, row, num in rows}
    return [
        BookingOut.model_validate(b).model_copy(update={"seat_labels": [labels.get(i, f"#{i}") for i in b.seat_ids]})
        for b in bookings
    ]


IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)]


@router.post(
    "/shows/{show_id}/bookings",
    response_model=BookingOut,
    status_code=status.HTTP_201_CREATED,
    tags=["booking"],
    responses={409: {"description": "Seats taken or under contention"}},
)
async def book_now(
    show_id: int,
    body: HoldRequest,
    user_id: UserId,
    service: Service,
    response: Response,
    idempotency_key: IdempotencyKey = None,
):
    """Book seats in one step (hold + confirm). All-or-nothing; returns a CONFIRMED booking."""
    booking, created = await service.book(
        show_id=show_id, user_id=user_id, seat_ids=body.seat_ids, idempotency_key=idempotency_key
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return (await with_seat_labels(service.session, [booking]))[0]


@router.post(
    "/shows/{show_id}/holds",
    response_model=BookingOut,
    status_code=status.HTTP_201_CREATED,
    tags=["booking"],
    responses={409: {"description": "Seats taken or under contention"}},
)
async def hold_seats(
    show_id: int,
    body: HoldRequest,
    user_id: UserId,
    service: Service,
    response: Response,
    idempotency_key: IdempotencyKey = None,
):
    """Two-step flow, step 1: hold all requested seats (all-or-nothing) for `HOLD_TTL_SECONDS`."""
    booking, created = await service.hold_seats(
        show_id=show_id, user_id=user_id, seat_ids=body.seat_ids, idempotency_key=idempotency_key
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return (await with_seat_labels(service.session, [booking]))[0]


@router.post("/bookings/{booking_id}/confirm", response_model=BookingOut, tags=["booking"])
async def confirm_booking(booking_id: uuid.UUID, user_id: UserId, service: Service):
    """Two-step flow, step 2: turn a hold into a confirmed booking."""
    booking = await service.confirm(booking_id, user_id)
    return (await with_seat_labels(service.session, [booking]))[0]


@router.post("/bookings/{booking_id}/cancel", response_model=BookingOut, tags=["booking"])
async def cancel_booking(booking_id: uuid.UUID, user_id: UserId, service: Service):
    booking = await service.cancel(booking_id, user_id)
    return (await with_seat_labels(service.session, [booking]))[0]


@router.get("/bookings/{booking_id}", response_model=BookingOut, tags=["booking"])
async def get_booking(booking_id: uuid.UUID, user_id: UserId, service: Service):
    booking = await service.get_booking(booking_id, user_id)
    return (await with_seat_labels(service.session, [booking]))[0]


@router.get("/bookings", response_model=list[BookingOut], tags=["booking"])
async def my_bookings(user_id: UserId, session: Session):
    async with session.begin():
        result = await session.execute(
            select(Booking).where(Booking.user_id == user_id).order_by(Booking.created_at.desc()).limit(50)
        )
        bookings = list(result.scalars())
    return await with_seat_labels(session, bookings)


# ----------------------------------------------------------------------- listings
@router.get("/movies", response_model=list[MovieOut], tags=["catalogue"])
async def list_movies(session: Session):
    async with session.begin():
        return list((await session.execute(select(Movie).order_by(Movie.title))).scalars())


@router.get("/shows", response_model=list[ShowListing], tags=["catalogue"])
async def list_shows(session: Session):
    """Upcoming shows with live seat availability (expired holds count as available)."""
    now = utcnow()
    available = or_(
        ShowSeat.status == SeatStatus.AVAILABLE,
        and_(ShowSeat.status == SeatStatus.HELD, ShowSeat.held_until <= now),
    )
    stmt = (
        select(
            Show,
            Movie,
            Screen.name,
            func.count(ShowSeat.seat_id),
            func.count(ShowSeat.seat_id).filter(available),
        )
        .join(Movie, Movie.id == Show.movie_id)
        .join(Screen, Screen.id == Show.screen_id)
        .join(ShowSeat, ShowSeat.show_id == Show.id)
        .where(Show.starts_at > now)
        .group_by(Show.id, Movie.id, Screen.name)
        .order_by(Show.starts_at)
    )
    async with session.begin():
        rows = (await session.execute(stmt)).all()
    return [
        ShowListing(
            id=show.id,
            movie_id=movie.id,
            movie_title=movie.title,
            duration_minutes=movie.duration_minutes,
            screen_id=show.screen_id,
            screen_name=screen_name,
            starts_at=show.starts_at,
            price_cents=show.price_cents,
            seats_total=total,
            seats_available=free,
        )
        for show, movie, screen_name, total, free in rows
    ]


# ----------------------------------------------------------------------- demo
class RaceRequest(BaseModel):
    seat_id: int
    users: int = Field(50, ge=2, le=200)


@router.post("/shows/{show_id}/race", tags=["demo"])
async def race_demo(show_id: int, body: RaceRequest, request: Request):
    """
    Demo: N different users try to hold the SAME seat at the same instant (true concurrency,
    each with its own DB connection). Exactly one must win. The winner's hold is then released.
    """
    state = request.app.state
    tag = uuid.uuid4().hex[:4]
    start = asyncio.Event()

    async def attempt(i: int) -> tuple[str, Booking | None]:
        async with state.sessionmaker() as session:
            service = BookingService(session, state.locker, state.settings)
            await start.wait()  # release all attempts at once
            try:
                booking, _ = await service.hold_seats(
                    show_id=show_id, user_id=f"racer-{tag}-{i}", seat_ids=[body.seat_id]
                )
                return "won", booking
            except DomainError as e:
                return ("rejected" if e.status_code == 409 else e.code), None
            except (DBAPIError, StaleDataError):
                return "rejected", None

    tasks = [asyncio.create_task(attempt(i)) for i in range(1, body.users + 1)]
    await asyncio.sleep(0.05)
    t0 = time.perf_counter()
    start.set()
    results = await asyncio.gather(*tasks)
    elapsed_ms = round((time.perf_counter() - t0) * 1000)

    winners = [b for outcome, b in results if outcome == "won"]
    for b in winners:  # put the seat back so the demo can be re-run
        async with state.sessionmaker() as session:
            await BookingService(session, state.locker, state.settings).cancel(b.id, b.user_id)

    return {
        "users": body.users,
        "elapsed_ms": elapsed_ms,
        "outcomes": dict(Counter(outcome for outcome, _ in results)),
        "winners": [b.user_id for b in winners],
    }
