import string
import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, Response, status
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import NotFound
from app.models import Movie, Screen, Seat, Show, ShowSeat
from app.schemas import (
    BookingOut,
    HoldRequest,
    MovieIn,
    MovieOut,
    ScreenIn,
    ScreenOut,
    SeatOut,
    ShowIn,
    ShowOut,
)
from app.services.booking import BookingService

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
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
):
    """Atomically hold all requested seats (all-or-nothing) for `HOLD_TTL_SECONDS`."""
    booking, created = await service.hold_seats(
        show_id=show_id, user_id=user_id, seat_ids=body.seat_ids, idempotency_key=idempotency_key
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return booking


@router.post("/bookings/{booking_id}/confirm", response_model=BookingOut, tags=["booking"])
async def confirm_booking(booking_id: uuid.UUID, user_id: UserId, service: Service):
    return await service.confirm(booking_id, user_id)


@router.post("/bookings/{booking_id}/cancel", response_model=BookingOut, tags=["booking"])
async def cancel_booking(booking_id: uuid.UUID, user_id: UserId, service: Service):
    return await service.cancel(booking_id, user_id)


@router.get("/bookings/{booking_id}", response_model=BookingOut, tags=["booking"])
async def get_booking(booking_id: uuid.UUID, user_id: UserId, service: Service):
    return await service.get_booking(booking_id, user_id)
