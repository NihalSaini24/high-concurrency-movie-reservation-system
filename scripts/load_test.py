"""
Hammer a running API with N concurrent users all trying to grab the SAME seat(s).

    python scripts/load_test.py --url http://localhost:8000 --users 500 --seats 2

Expected result: exactly one 201, everything else 409, and the seat map shows the
seats held by that single winner.
"""

import argparse
import asyncio
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx


async def setup(client: httpx.AsyncClient) -> tuple[int, list[int]]:
    stamp = int(time.time() * 1000)
    movie = (await client.post("/movies", json={"title": "Load Test", "duration_minutes": 120})).json()
    screen = (await client.post("/screens", json={"name": f"load-{stamp}", "rows": 5, "seats_per_row": 10})).json()
    show = (
        await client.post(
            "/shows",
            json={
                "movie_id": movie["id"],
                "screen_id": screen["id"],
                "starts_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                "price_cents": 1000,
            },
        )
    ).json()
    seats = (await client.get(f"/shows/{show['id']}/seats")).json()
    return show["id"], [s["seat_id"] for s in seats]


async def main(url: str, users: int, n_seats: int) -> None:
    limits = httpx.Limits(max_connections=users, max_keepalive_connections=users)
    async with httpx.AsyncClient(base_url=url, limits=limits, timeout=30) as client:
        show_id, seats = await setup(client)
        target = seats[:n_seats]
        print(f"show={show_id} target seats={target} users={users}")

        start = asyncio.Event()

        async def attempt(i: int) -> int:
            await start.wait()
            r = await client.post(
                f"/shows/{show_id}/holds", json={"seat_ids": target}, headers={"X-User-Id": f"user-{i}"}
            )
            return r.status_code

        tasks = [asyncio.create_task(attempt(i)) for i in range(users)]
        await asyncio.sleep(0.2)
        t0 = time.perf_counter()
        start.set()  # release everyone at once
        codes = await asyncio.gather(*tasks)
        elapsed = time.perf_counter() - t0

        print(f"status codes: {dict(Counter(codes))} in {elapsed:.2f}s")
        held = [s for s in (await client.get(f"/shows/{show_id}/seats")).json() if s["seat_id"] in target]
        print("seat states:", {s["seat_id"]: s["status"] for s in held})
        assert Counter(codes)[201] == 1, "RACE CONDITION: expected exactly one winner"
        print("OK - exactly one winner, no double booking")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--users", type=int, default=200)
    p.add_argument("--seats", type=int, default=1)
    a = p.parse_args()
    asyncio.run(main(a.url, a.users, a.seats))
