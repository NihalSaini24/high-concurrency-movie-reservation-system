import asyncio
import contextlib
import logging
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from redis.asyncio import Redis
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm.exc import StaleDataError

from app.api import router
from app.config import LockStrategy, Settings, get_settings
from app.db import create_schema, make_engine, make_sessionmaker
from app.errors import DomainError, dbapi_error_handler, domain_error_handler, stale_data_handler
from app.locking import PessimisticLocker, RedisLocker
from app.seed import seed_demo_data
from app.services.booking import sweep_expired_holds

STATIC_DIR = Path(__file__).parent / "static"

log = logging.getLogger("reservations")


async def _sweeper(app: FastAPI, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            async with app.state.sessionmaker() as session:
                if released := await sweep_expired_holds(session):
                    log.info("released %d expired seat holds", released)
        except Exception:  # keep sweeping even if one pass fails
            log.exception("expired-hold sweep failed")


def create_app(settings: Settings | None = None, redis: Redis | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine = make_engine(settings)
        await create_schema(engine)
        app.state.settings = settings
        app.state.sessionmaker = make_sessionmaker(engine)
        if settings.seed_demo_data:
            async with app.state.sessionmaker() as session:
                if await seed_demo_data(session):
                    log.info("seeded demo movies and shows")

        owned_redis = None
        if settings.lock_strategy == LockStrategy.REDIS:
            client = redis or (owned_redis := Redis.from_url(settings.redis_url))
            app.state.locker = RedisLocker(client, settings.redis_lock_ttl_ms, settings.redis_lock_wait_ms)
        else:
            app.state.locker = PessimisticLocker(settings.pg_lock_timeout_ms)
        log.info("lock strategy: %s", settings.lock_strategy.value)

        sweeper = None
        if settings.sweep_interval_seconds > 0:
            sweeper = asyncio.create_task(_sweeper(app, settings.sweep_interval_seconds))
        try:
            yield
        finally:
            if sweeper:
                sweeper.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sweeper
            if owned_redis:
                await owned_redis.aclose()
            await engine.dispose()

    app = FastAPI(title="High-Concurrency Movie Reservation API", version="1.0.0", lifespan=lifespan)
    app.include_router(router)
    app.add_exception_handler(DomainError, domain_error_handler)
    app.add_exception_handler(StaleDataError, stale_data_handler)
    app.add_exception_handler(DBAPIError, dbapi_error_handler)

    # Web UI: a single static page that talks to the JSON API above.
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.middleware("http")
    async def no_stale_ui(request, call_next):
        # Make browsers revalidate the UI files so a rebuilt app never runs an old cached script.
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/health", tags=["ops"])
    async def health():
        return {"status": "ok", "lock_strategy": settings.lock_strategy.value}

    return app


app = create_app()
