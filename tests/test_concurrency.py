"""
Race-condition tests. Every test runs twice: once with SELECT FOR UPDATE, once with Redis locks.
Requests are fired truly concurrently (asyncio.gather over a pooled async DB driver), so
they interleave inside PostgreSQL exactly as parallel HTTP requests would.
"""

import asyncio
import random
from collections import Counter

from sqlalchemy import select

from app.models import Booking, BookingStatus, SeatStatus, ShowSeat
from tests.conftest import create_show


async def hold(client, show_id, user, seat_ids, key=None):
    headers = {"X-User-Id": user}
    if key:
        headers["Idempotency-Key"] = key
    return await client.post(f"/shows/{show_id}/holds", json={"seat_ids": seat_ids}, headers=headers)


async def db_state(client, show_id):
    async with client.app.state.sessionmaker() as s, s.begin():
        seats = (await s.execute(select(ShowSeat).where(ShowSeat.show_id == show_id))).scalars().all()
        bookings = (await s.execute(select(Booking).where(Booking.show_id == show_id))).scalars().all()
    return seats, bookings


async def test_many_users_one_seat_exactly_one_wins(client):
    show_id, seats = await create_show(client)
    target = seats[0]

    responses = await asyncio.gather(*(hold(client, show_id, f"user-{i}", [target]) for i in range(100)))

    codes = Counter(r.status_code for r in responses)
    assert codes == {201: 1, 409: 99}, codes
    winner = next(r.json() for r in responses if r.status_code == 201)

    db_seats, bookings = await db_state(client, show_id)
    seat = next(s for s in db_seats if s.seat_id == target)
    assert seat.status == SeatStatus.HELD and str(seat.booking_id) == winner["id"]
    assert len(bookings) == 1


async def test_overlapping_multi_seat_requests_never_double_book(client):
    """Random overlapping seat sets ({1,2}, {2,3}, {3,1}...) - also exercises deadlock avoidance."""
    show_id, seats = await create_show(client, rows=1, seats_per_row=12)
    rng = random.Random(42)
    requests = [rng.sample(seats, rng.randint(1, 4)) for _ in range(150)]

    responses = await asyncio.gather(*(hold(client, show_id, f"u{i}", req) for i, req in enumerate(requests)))

    assert {r.status_code for r in responses} <= {201, 409}, [r.text for r in responses if r.status_code >= 500]
    winners = [r.json() for r in responses if r.status_code == 201]
    claimed = [sid for w in winners for sid in w["seat_ids"]]
    assert len(claimed) == len(set(claimed)), "a seat was handed to two bookings"

    db_seats, bookings = await db_state(client, show_id)
    owner = {s.seat_id: str(s.booking_id) for s in db_seats if s.status == SeatStatus.HELD}
    for w in winners:  # every winner really owns all of its seats (all-or-nothing)
        assert all(owner[sid] == w["id"] for sid in w["seat_ids"])
    assert len(owner) == len(claimed)
    assert len(bookings) == len(winners)


async def test_concurrent_idempotent_retries_create_one_booking(client):
    show_id, seats = await create_show(client)

    responses = await asyncio.gather(
        *(hold(client, show_id, "alice", seats[:2], key="checkout-123") for _ in range(20))
    )

    assert all(r.status_code in (200, 201) for r in responses), [r.text for r in responses]
    assert len({r.json()["id"] for r in responses}) == 1
    assert sum(r.status_code == 201 for r in responses) == 1
    _, bookings = await db_state(client, show_id)
    assert len(bookings) == 1


async def test_racing_confirm_and_cancel_resolve_consistently(client):
    show_id, seats = await create_show(client)
    booking = (await hold(client, show_id, "bob", seats[:3])).json()
    h = {"X-User-Id": "bob"}

    results = await asyncio.gather(
        *[client.post(f"/bookings/{booking['id']}/confirm", headers=h) for _ in range(10)],
        *[client.post(f"/bookings/{booking['id']}/cancel", headers=h) for _ in range(10)],
    )
    assert all(r.status_code in (200, 409) for r in results), [r.text for r in results]

    db_seats, (final,) = await db_state(client, show_id)
    mine = [s for s in db_seats if s.seat_id in booking["seat_ids"]]
    if final.status == BookingStatus.CONFIRMED:
        assert all(s.status == SeatStatus.BOOKED and s.booking_id == final.id for s in mine)
    else:
        assert final.status == BookingStatus.CANCELLED
        assert all(s.status == SeatStatus.AVAILABLE and s.booking_id is None for s in mine)


async def test_released_seat_race_after_cancel(client):
    """Seat freed by a cancel is contested by many users again - still exactly one winner."""
    show_id, seats = await create_show(client)
    first = (await hold(client, show_id, "carol", [seats[0]])).json()
    await client.post(f"/bookings/{first['id']}/cancel", headers={"X-User-Id": "carol"})

    responses = await asyncio.gather(*(hold(client, show_id, f"user-{i}", [seats[0]]) for i in range(50)))
    assert Counter(r.status_code for r in responses) == {201: 1, 409: 49}


async def test_book_now_race_exactly_one_winner(client):
    show_id, seats = await create_show(client)
    responses = await asyncio.gather(
        *(client.post(f"/shows/{show_id}/bookings", json={"seat_ids": [seats[3]]}, headers={"X-User-Id": f"u{i}"})
          for i in range(60))
    )
    assert Counter(r.status_code for r in responses) == {201: 1, 409: 59}
    winner = next(r.json() for r in responses if r.status_code == 201)
    assert winner["status"] == "CONFIRMED"
