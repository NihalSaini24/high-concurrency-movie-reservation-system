from enum import Enum
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class LockStrategy(str, Enum):
    PESSIMISTIC = "pessimistic"  # PostgreSQL SELECT ... FOR UPDATE
    REDIS = "redis"  # Distributed Redis lock + optimistic version fencing in PostgreSQL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/movies"
    redis_url: str = "redis://localhost:6379/0"
    lock_strategy: LockStrategy = LockStrategy.PESSIMISTIC

    # How long a seat stays HELD for a user before it is released back to the pool.
    hold_ttl_seconds: int = 300
    max_seats_per_booking: int = 10

    # Pessimistic strategy: max time a transaction waits for a row lock before giving up (409).
    pg_lock_timeout_ms: int = 3000

    # Redis strategy: lock lease (auto-expires if the holder dies) and max time to wait for it.
    redis_lock_ttl_ms: int = 10_000
    redis_lock_wait_ms: int = 3000

    # Background sweeper that releases expired holds. 0 disables it (expired holds are
    # still treated as available lazily, so correctness never depends on the sweeper).
    sweep_interval_seconds: float = 30

    # Load a few demo movies/shows on startup when there are no upcoming shows.
    seed_demo_data: bool = True

    db_pool_size: int = 20
    db_max_overflow: int = 30


@lru_cache
def get_settings() -> Settings:
    return Settings()
