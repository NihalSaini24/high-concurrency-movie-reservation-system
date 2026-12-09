"""
Test fixtures run against a REAL PostgreSQL (row locks can't be faked):

* If TEST_DATABASE_URL is set (e.g. the docker-compose Postgres), it is used.
* Otherwise an embedded PostgreSQL is started via the `pgserver` package.

Redis: TEST_REDIS_URL if set, else fakeredis (with Lua support via `lupa`).
"""

import os
import tempfile
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import LockStrategy, Settings
from app.main import create_app


@pytest.fixture(scope="session")
def database_url():
    if url := os.environ.get("TEST_DATABASE_URL"):
        yield url
        return
    import pgserver

    with tempfile.TemporaryDirectory(prefix="pgtest") as d:
        srv = pgserver.get_server(d, cleanup_mode="stop")
        uri = srv.get_uri()  # postgresql://postgres:@/postgres?host=/tmp/...
        yield uri.replace("postgresql://", "postgresql+asyncpg://", 1)


@pytest.fixture
async def redis_client():
    if url := os.environ.get("TEST_REDIS_URL"):
        from redis.asyncio import Redis

        client = Redis.from_url(url)
    else:
        import fakeredis

        client = fakeredis.FakeAsyncRedis()
    await client.flushdb()
    yield client
    await client.aclose()


@pytest.fixture
def make_client(database_url, redis_client):
    """Factory: build an app + HTTP client for a given lock strategy / settings override."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _make(strategy: LockStrategy, **overrides):
        settings = Settings(
            database_url=database_url,
            lock_strategy=strategy,
            sweep_interval_seconds=0,
            seed_demo_data=False,
            db_pool_size=20,
            db_max_overflow=20,
            **overrides,
        )
        app = create_app(settings, redis=redis_client)
        async with app.router.lifespan_context(app):
            async with app.state.sessionmaker() as s, s.begin():
                await s.execute(
                    text("TRUNCATE show_seats, bookings, shows, seats, screens, movies RESTART IDENTITY CASCADE")
                )
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                client.app = app
                yield client

    return _make


@pytest.fixture(params=[LockStrategy.PESSIMISTIC, LockStrategy.REDIS], ids=["pg-for-update", "redis-lock"])
def strategy(request):
    return request.param


@pytest.fixture
async def client(make_client, strategy):
    async with make_client(strategy) as c:
        yield c


async def create_show(client, rows=2, seats_per_row=5, price_cents=1200) -> tuple[int, list[int]]:
    movie = (await client.post("/movies", json={"title": "Inception", "duration_minutes": 148})).json()
    screen = (
        await client.post("/screens", json={"name": f"Screen-{movie['id']}", "rows": rows, "seats_per_row": seats_per_row})
    ).json()
    show = (
        await client.post(
            "/shows",
            json={
                "movie_id": movie["id"],
                "screen_id": screen["id"],
                "starts_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                "price_cents": price_cents,
            },
        )
    ).json()
    seats = (await client.get(f"/shows/{show['id']}/seats")).json()
    return show["id"], [s["seat_id"] for s in seats]
