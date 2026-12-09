import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    ARRAY,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class SeatStatus(str, enum.Enum):
    AVAILABLE = "AVAILABLE"
    HELD = "HELD"
    BOOKED = "BOOKED"


class BookingStatus(str, enum.Enum):
    PENDING = "PENDING"  # seats held, awaiting confirmation (payment)
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class Movie(Base):
    __tablename__ = "movies"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    duration_minutes: Mapped[int]


class Screen(Base):
    __tablename__ = "screens"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    seats: Mapped[list["Seat"]] = relationship(back_populates="screen")


class Seat(Base):
    """Physical seat in a screen. Static layout, never locked."""

    __tablename__ = "seats"
    __table_args__ = (UniqueConstraint("screen_id", "row_label", "number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    screen_id: Mapped[int] = mapped_column(ForeignKey("screens.id", ondelete="CASCADE"))
    row_label: Mapped[str] = mapped_column(String(4))
    number: Mapped[int]
    screen: Mapped[Screen] = relationship(back_populates="seats")


class Show(Base):
    __tablename__ = "shows"

    id: Mapped[int] = mapped_column(primary_key=True)
    movie_id: Mapped[int] = mapped_column(ForeignKey("movies.id"))
    screen_id: Mapped[int] = mapped_column(ForeignKey("screens.id"))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    price_cents: Mapped[int]


class ShowSeat(Base):
    """
    Per-show seat inventory. This row is the unit of locking: every state change of a
    seat for a show goes through exactly one row, so row-level locks (or a Redis lock
    keyed by the same (show_id, seat_id)) fully serialise competing bookings.

    `version` is used by SQLAlchemy as an optimistic-concurrency counter: every UPDATE
    is issued as `... WHERE version = :expected`, which acts as a fencing token for the
    Redis strategy (a writer whose lock lease silently expired cannot clobber a newer
    write).
    """

    __tablename__ = "show_seats"
    __table_args__ = (
        CheckConstraint(
            "(status = 'AVAILABLE' AND booking_id IS NULL AND held_until IS NULL)"
            " OR (status = 'HELD' AND booking_id IS NOT NULL AND held_until IS NOT NULL)"
            " OR (status = 'BOOKED' AND booking_id IS NOT NULL)",
            name="show_seat_state_consistent",
        ),
        Index("ix_show_seats_expired_holds", "held_until", postgresql_where="status = 'HELD'"),
        Index("ix_show_seats_booking", "booking_id"),
    )

    show_id: Mapped[int] = mapped_column(ForeignKey("shows.id", ondelete="CASCADE"), primary_key=True)
    seat_id: Mapped[int] = mapped_column(ForeignKey("seats.id"), primary_key=True)
    status: Mapped[SeatStatus] = mapped_column(
        Enum(SeatStatus, name="seat_status"), default=SeatStatus.AVAILABLE
    )
    booking_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id"), nullable=True
    )
    held_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)

    __mapper_args__ = {"version_id_col": version}

    def is_available(self, now: datetime) -> bool:
        if self.status == SeatStatus.AVAILABLE:
            return True
        # Lazy expiry: an expired hold is as good as available.
        return self.status == SeatStatus.HELD and self.held_until is not None and self.held_until <= now


class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (UniqueConstraint("user_id", "idempotency_key", name="uq_booking_idempotency"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    show_id: Mapped[int] = mapped_column(ForeignKey("shows.id"))
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    seat_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    status: Mapped[BookingStatus] = mapped_column(Enum(BookingStatus, name="booking_status"))
    total_cents: Mapped[int]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Fetch server-generated timestamps via RETURNING so they never need a lazy load.
    __mapper_args__ = {"eager_defaults": True}
