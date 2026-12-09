"""
Seat locking strategies.

Every write path in the booking service follows the same shape:

    async with locker.guard(show_id, seat_ids):        # (1) cross-process mutual exclusion
        async with session.begin():                     # (2) DB transaction
            rows = await locker.fetch_seats(...)        # (3) read seat rows (locked or not)
            ...validate + mutate rows...
        # commit happens here, BEFORE the guard is released

Two interchangeable implementations:

* PessimisticLocker - (1) is a no-op; (3) is `SELECT ... FOR UPDATE` ordered by seat_id.
  PostgreSQL row locks provide the mutual exclusion and are released on commit/rollback.

* RedisLocker - (1) atomically acquires one Redis key per seat (all-or-nothing, via Lua);
  (3) is a plain SELECT. Because a Redis lease can expire under a stalled process (GC
  pause, network partition), the DB write is additionally fenced by the optimistic
  `version` column on ShowSeat: a stale writer gets StaleDataError instead of
  overwriting someone else's booking.
"""

from __future__ import annotations

import asyncio
import random
import secrets
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Protocol

from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import LockContention
from app.models import ShowSeat


class SeatLocker(Protocol):
    def guard(self, show_id: int, seat_ids: Sequence[int]) -> AsyncIterator[None]: ...

    async def fetch_seats(
        self, session: AsyncSession, show_id: int, seat_ids: Sequence[int]
    ) -> list[ShowSeat]: ...


def _seat_query(show_id: int, seat_ids: Sequence[int]):
    # ORDER BY seat_id gives every transaction the same lock acquisition order, which
    # prevents deadlocks when two requests ask for overlapping seat sets ({1,2} vs {2,1}).
    return (
        select(ShowSeat)
        .where(ShowSeat.show_id == show_id, ShowSeat.seat_id.in_(seat_ids))
        .order_by(ShowSeat.seat_id)
        .execution_options(populate_existing=True)
    )


class PessimisticLocker:
    """PostgreSQL row-level locks via SELECT ... FOR UPDATE."""

    def __init__(self, lock_timeout_ms: int) -> None:
        self.lock_timeout_ms = int(lock_timeout_ms)

    @asynccontextmanager
    async def guard(self, show_id: int, seat_ids: Sequence[int]) -> AsyncIterator[None]:
        yield  # mutual exclusion comes from the row locks taken in fetch_seats

    async def fetch_seats(
        self, session: AsyncSession, show_id: int, seat_ids: Sequence[int]
    ) -> list[ShowSeat]:
        # Bound how long we queue behind another transaction; on timeout PostgreSQL raises
        # lock_not_available (55P03), which the API maps to 409 "retry".
        await session.execute(text(f"SET LOCAL lock_timeout = '{self.lock_timeout_ms}ms'"))
        result = await session.execute(_seat_query(show_id, seat_ids).with_for_update())
        return list(result.scalars().all())


# KEYS = lock keys, ARGV[1] = owner token, ARGV[2] = lease in ms.
# Acquire all keys or none - partial acquisition is what causes distributed deadlocks.
_ACQUIRE_ALL = """
for i = 1, #KEYS do
    if redis.call('EXISTS', KEYS[i]) == 1 then
        return 0
    end
end
for i = 1, #KEYS do
    redis.call('SET', KEYS[i], ARGV[1], 'PX', ARGV[2])
end
return 1
"""

# Only delete keys we still own; never release a lock another process now holds.
_RELEASE_OWNED = """
local released = 0
for i = 1, #KEYS do
    if redis.call('GET', KEYS[i]) == ARGV[1] then
        redis.call('DEL', KEYS[i])
        released = released + 1
    end
end
return released
"""


class RedisLocker:
    """Distributed lock across all API instances, one Redis key per (show, seat)."""

    def __init__(self, redis: Redis, lease_ms: int, wait_ms: int) -> None:
        self.redis = redis
        self.lease_ms = lease_ms
        self.wait_ms = wait_ms
        self._acquire = redis.register_script(_ACQUIRE_ALL)
        self._release = redis.register_script(_RELEASE_OWNED)

    @staticmethod
    def keys_for(show_id: int, seat_ids: Sequence[int]) -> list[str]:
        # The {show:N} hash tag pins all keys of a show to one Redis Cluster slot,
        # which multi-key Lua scripts require.
        return [f"lock:{{show:{show_id}}}:seat:{sid}" for sid in sorted(set(seat_ids))]

    @asynccontextmanager
    async def guard(self, show_id: int, seat_ids: Sequence[int]) -> AsyncIterator[None]:
        keys = self.keys_for(show_id, seat_ids)
        token = secrets.token_hex(16)
        deadline = time.monotonic() + self.wait_ms / 1000
        backoff = 0.005
        while not await self._acquire(keys=keys, args=[token, self.lease_ms]):
            if time.monotonic() >= deadline:
                raise LockContention("Seats are being booked by someone else, please retry")
            # Jittered exponential backoff avoids a thundering herd on hot seats.
            await asyncio.sleep(backoff * (0.5 + random.random()))
            backoff = min(backoff * 2, 0.1)
        try:
            yield
        finally:
            await self._release(keys=keys, args=[token])

    async def fetch_seats(
        self, session: AsyncSession, show_id: int, seat_ids: Sequence[int]
    ) -> list[ShowSeat]:
        result = await session.execute(_seat_query(show_id, seat_ids))
        return list(result.scalars().all())
