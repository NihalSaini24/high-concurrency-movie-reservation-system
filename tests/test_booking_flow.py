import asyncio
from collections import Counter

from sqlalchemy import select, update
from sqlalchemy.orm.exc import StaleDataError

from app.config import LockStrategy
from app.models import SeatStatus, ShowSeat
from app.services.booking import sweep_expired_holds
from tests.conftest import create_show


async def test_hold_confirm_happy_path(client):
    show_id, seats = await create_show(client, price_cents=1500)
    h = {"X-User-Id": "alice"}

    r = await client.post(f"/shows/{show_id}/holds", json={"seat_ids": seats[:2]}, headers=h)
    assert r.status_code == 201
    booking = r.json()
    assert booking["status"] == "PENDING" and booking["total_cents"] == 3000

    seat_map = {s["seat_id"]: s for s in (await client.get(f"/shows/{show_id}/seats")).json()}
    assert seat_map[seats[0]]["status"] == "HELD" and not seat_map[seats[0]]["available"]

    r = await client.post(f"/bookings/{booking['id']}/confirm", headers=h)
    assert r.status_code == 200 and r.json()["status"] == "CONFIRMED"
    # confirm is idempotent
    assert (await client.post(f"/bookings/{booking['id']}/confirm", headers=h)).json()["status"] == "CONFIRMED"

    seat_map = {s["seat_id"]: s for s in (await client.get(f"/shows/{show_id}/seats")).json()}
    assert seat_map[seats[0]]["status"] == "BOOKED"

    # Someone else can't take a booked seat
    r = await client.post(f"/shows/{show_id}/holds", json={"seat_ids": [seats[1]]}, headers={"X-User-Id": "bob"})
    assert r.status_code == 409 and r.json()["seat_ids"] == [seats[1]]


async def test_other_user_cannot_touch_booking(client):
    show_id, seats = await create_show(client)
    b = (await client.post(f"/shows/{show_id}/holds", json={"seat_ids": [seats[0]]}, headers={"X-User-Id": "a"})).json()
    r = await client.post(f"/bookings/{b['id']}/confirm", headers={"X-User-Id": "mallory"})
    assert r.status_code == 403


async def test_unknown_seat_and_validation(client):
    show_id, seats = await create_show(client, rows=2, seats_per_row=6)  # 12 seats > max of 10
    h = {"X-User-Id": "a"}
    assert (await client.post(f"/shows/{show_id}/holds", json={"seat_ids": [999999]}, headers=h)).status_code == 404
    assert (await client.post(f"/shows/{show_id}/holds", json={"seat_ids": []}, headers=h)).status_code == 422
    assert (await client.post(f"/shows/{show_id}/holds", json={"seat_ids": seats}, headers=h)).status_code == 400
    assert (await client.post("/shows/424242/holds", json={"seat_ids": [1]}, headers=h)).status_code == 404


async def test_expired_hold_is_reclaimable_and_cannot_be_confirmed(make_client, strategy):
    async with make_client(strategy, hold_ttl_seconds=1) as client:
        show_id, seats = await create_show(client)
        stale = (
            await client.post(f"/shows/{show_id}/holds", json={"seat_ids": [seats[0]]}, headers={"X-User-Id": "slow"})
        ).json()
        await asyncio.sleep(1.2)

        # Lazy expiry: seat is available again even though the sweeper hasn't run.
        r = await client.post(f"/shows/{show_id}/holds", json={"seat_ids": [seats[0]]}, headers={"X-User-Id": "fast"})
        assert r.status_code == 201

        r = await client.post(f"/bookings/{stale['id']}/confirm", headers={"X-User-Id": "slow"})
        assert r.status_code == 410
        assert (await client.get(f"/bookings/{stale['id']}", headers={"X-User-Id": "slow"})).json()["status"] == "EXPIRED"


async def test_sweeper_releases_expired_holds(make_client, strategy):
    async with make_client(strategy, hold_ttl_seconds=1) as client:
        show_id, seats = await create_show(client)
        b = (await client.post(f"/shows/{show_id}/holds", json={"seat_ids": seats[:3]}, headers={"X-User-Id": "u"})).json()
        await asyncio.sleep(1.2)
        async with client.app.state.sessionmaker() as s:
            assert await sweep_expired_holds(s) == 3
        statuses = Counter(x["status"] for x in (await client.get(f"/shows/{show_id}/seats")).json())
        assert statuses == {"AVAILABLE": len(seats)}
        assert (await client.get(f"/bookings/{b['id']}", headers={"X-User-Id": "u"})).json()["status"] == "EXPIRED"


async def test_version_column_fences_stale_writer(make_client):
    """
    The Redis-lock safety net: if a lock lease expires while a process is paused, its
    eventual write must not clobber a newer one. The optimistic `version` check turns
    that write into StaleDataError (-> HTTP 409) instead of a silent double booking.
    """
    async with make_client(LockStrategy.REDIS) as client:
        show_id, seats = await create_show(client)
        maker = client.app.state.sessionmaker

        async with maker() as stale:
            await stale.begin()
            row = (
                await stale.execute(select(ShowSeat).where(ShowSeat.show_id == show_id, ShowSeat.seat_id == seats[0]))
            ).scalar_one()

            # Meanwhile another writer (who now holds the lock) changes the seat.
            async with maker() as other, other.begin():
                await other.execute(
                    update(ShowSeat)
                    .where(ShowSeat.show_id == show_id, ShowSeat.seat_id == seats[0])
                    .values(version=ShowSeat.version + 1)
                )

            row.status = SeatStatus.BOOKED
            try:
                await stale.flush()
                raise AssertionError("stale write was not fenced")
            except StaleDataError:
                await stale.rollback()


async def test_book_now_confirms_in_one_step(client):
    show_id, seats = await create_show(client, price_cents=1000)
    h = {"X-User-Id": "dana", "Idempotency-Key": "k1"}

    r = await client.post(f"/shows/{show_id}/bookings", json={"seat_ids": seats[:2]}, headers=h)
    assert r.status_code == 201
    b = r.json()
    assert b["status"] == "CONFIRMED" and b["total_cents"] == 2000
    assert b["seat_labels"] == ["A1", "A2"]

    # Retry with the same idempotency key returns the same booking, no double booking.
    again = await client.post(f"/shows/{show_id}/bookings", json={"seat_ids": seats[:2]}, headers=h)
    assert again.status_code == 200 and again.json()["id"] == b["id"]

    seat_map = {s["seat_id"]: s["status"] for s in (await client.get(f"/shows/{show_id}/seats")).json()}
    assert seat_map[seats[0]] == seat_map[seats[1]] == "BOOKED"

    mine = (await client.get("/bookings", headers={"X-User-Id": "dana"})).json()
    assert [m["id"] for m in mine] == [b["id"]] and mine[0]["seat_labels"] == ["A1", "A2"]

    r = await client.post(f"/shows/{show_id}/bookings", json={"seat_ids": [seats[1]]}, headers={"X-User-Id": "eve"})
    assert r.status_code == 409
