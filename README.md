# High-Concurrency Movie Reservation System

A FastAPI and PostgreSQL API for booking cinema seats. When many users try to book the
same seat at the same moment, exactly one succeeds. You can choose between two locking
strategies with one setting:

| `LOCK_STRATEGY` | How it stops two users getting the same seat |
|---|---|
| `pessimistic` (default) | PostgreSQL row locks: `SELECT … FOR UPDATE` on the seat rows, always in `seat_id` order |
| `redis` | A Redis lock on every requested seat, taken all at once by a Lua script. A `version` column in PostgreSQL also rejects stale writes |

## Quick start

```bash
docker compose up -d --build                       # API (4 workers) + Postgres + Redis, in the background
LOCK_STRATEGY=redis docker compose up -d --build   # same, using Redis locks
docker compose down                                # stop everything
```

Then open **http://localhost:8000** for the web app. On first start it loads some demo movies
and shows (turn this off with `SEED_DEMO_DATA=false`).

- **Book seats:** pick a show, click seats, then **Hold seats**. Confirm before the countdown runs out.
- **See the locking work:** open the page in two browser windows, give each a different
  name in *Signed in as*, and try to grab the same seat. The seat map refreshes every 2 seconds.
- **⚡ Race test:** sends up to 200 truly simultaneous requests for one seat (fired from the
  server, because a browser only sends about 6 requests at a time) and shows that exactly one wins.
- API docs: http://localhost:8000/docs

From the command line: `python scripts/load_test.py --users 500 --seats 2` sends 500
concurrent HTTP requests at the same 2 seats.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Web UI |
| GET | `/shows`, `/movies` | Upcoming shows with live seat counts, and the movie list |
| POST | `/movies`, `/screens`, `/shows` | Admin setup. Creating a show also creates one `show_seats` row per seat |
| GET | `/shows/{id}/seats` | Seat map. It is a plain read, so it never waits on bookings in progress |
| POST | `/shows/{id}/holds` | Hold `seat_ids` for `HOLD_TTL_SECONDS`. You get all the seats or none. Returns `201`, or `409` with the seats that are taken |
| POST | `/bookings/{id}/confirm` | Turns HELD into BOOKED (this is where payment would happen). Returns `410` if the hold has expired |
| POST | `/bookings/{id}/cancel` | Releases the seats |
| GET | `/bookings/{id}`, `/bookings` | One booking's status, or the caller's bookings |
| POST | `/shows/{id}/race` | Demo: N simultaneous holds on one seat from the server side. Reports the outcome, then releases the seat |

The caller is identified by the `X-User-Id` header, which stands in for real auth.
`POST /holds` accepts an `Idempotency-Key` header, so a client can retry safely: concurrent
retries with the same key create only one booking.

## Design

### Data model: one row per seat per show

`show_seats(show_id, seat_id, status, booking_id, held_until, version)` stores the state of
each seat for each show. Each seat can only change state through its own row, so locking
that row is enough to stop two bookings from clashing. A `CHECK` constraint also makes sure
`status`, `booking_id` and `held_until` always agree with each other.

Seat lifecycle: `AVAILABLE → HELD (TTL) → BOOKED`, and from HELD or BOOKED back to
`AVAILABLE` on cancel or expiry.

### Every write follows the same pattern

```python
async with locker.guard(show_id, seat_ids):        # Redis: distributed lock. Pessimistic: does nothing
    async with session.begin():                     # one DB transaction
        rows = await locker.fetch_seats(...)        # Pessimistic: SELECT … FOR UPDATE. Redis: plain SELECT
        # check that every seat is available, then mutate the rows
    # COMMIT happens here, before the guard is released
```

### Strategy 1: `SELECT … FOR UPDATE` (pessimistic)
- Row locks belong to the transaction, so they are released automatically on commit,
  rollback or a crashed connection. A lock can never be left behind.
- **Avoiding deadlocks:** rows are always locked `ORDER BY seat_id`. Without this, a request
  for seats {1,2} and a request for {2,1} could each wait on the other forever.
- **No unbounded waiting:** `SET LOCAL lock_timeout` limits how long a request waits for a
  lock. If it times out (`55P03`), the API returns `409 lock_contention`, which the client
  can retry.
- Under READ COMMITTED, a transaction that waited for a lock re-reads the row once it gets
  the lock. So the request that lost the race sees `HELD` and gets a `409`.

### Strategy 2: Redis distributed lock
- Each seat gets a key `lock:{show:N}:seat:M`. One Lua script takes all the keys or none of
  them. If a script took some keys and then waited for the rest, two requests could
  deadlock.
- Each lock is stored with a random owner token and a lease (`PX`). It is released by a Lua
  script that deletes a key only if it still holds our token, so we never release a lock
  that someone else now holds.
- When a lock is busy, the request retries with jittered exponential backoff until
  `REDIS_LOCK_WAIT_MS`, then returns `409`.
- The `{show:N}` hash tag puts all of a show's keys in the same Redis Cluster slot, which
  multi-key Lua scripts require.
- **Fencing:** a Redis lease can run out while its holder is paused (GC, network stall). In
  that case a second process can take the lock while the first still thinks it holds it.
  To stop the first process from overwriting the second's booking, every write to
  `show_seats` uses SQLAlchemy's `version_id_col` (`UPDATE … WHERE version = :seen`). A stale
  writer updates 0 rows, gets a `StaleDataError`, and the API returns `409`. The database
  stays correct even if Redis lets two processes in at once.

### Which one to use?
- **Pessimistic** is simpler, keeps all correctness in one place (the database), and needs
  no extra infrastructure. It is the right default.
- **Redis** moves contention on popular seats out of PostgreSQL. Requests that lose the race
  are rejected in Redis without using a DB connection or holding row locks. This helps when
  thousands of users hit the same few seats, for example when a premiere goes on sale.

### Hold expiry
- **Lazy expiry:** a `HELD` seat whose `held_until` has passed counts as available, both
  when booking and on the seat map. Correctness therefore never depends on a background job.
- **Sweeper:** a background task (`SWEEP_INTERVAL_SECONDS`) tidies up expired holds in bulk
  and marks their bookings `EXPIRED`. Its `UPDATE … WHERE status='HELD' AND held_until <= now`
  re-checks rows that are locked by other transactions, and it increments `version`. This
  means it can never overwrite a confirm that happens at the same time.
- Confirming a booking whose seats were lost after expiry returns `410` and marks the
  booking `EXPIRED`.

## Configuration (env vars)

| Var | Default | |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://postgres:postgres@localhost:5432/movies` | |
| `REDIS_URL` | `redis://localhost:6379/0` | used only when `LOCK_STRATEGY=redis` |
| `LOCK_STRATEGY` | `pessimistic` | `pessimistic` or `redis` |
| `HOLD_TTL_SECONDS` | `300` | how long a seat hold lasts |
| `MAX_SEATS_PER_BOOKING` | `10` | |
| `PG_LOCK_TIMEOUT_MS` | `3000` | longest wait for a row lock |
| `REDIS_LOCK_TTL_MS` / `REDIS_LOCK_WAIT_MS` | `10000` / `3000` | lock lease / longest wait to get the lock |
| `SWEEP_INTERVAL_SECONDS` | `30` | `0` turns the sweeper off |
| `SEED_DEMO_DATA` | `true` | load demo movies and shows when there are no upcoming shows |

## Tests

```bash
pip install -r requirements-dev.txt
pytest -v
```

The tests use a **real PostgreSQL**, because row locks can't be faked. By default they start
an embedded instance through `pgserver`. To use your own instead, set
`TEST_DATABASE_URL=postgresql+asyncpg://…`, and optionally `TEST_REDIS_URL` (otherwise
fakeredis with Lua is used). Every test runs once with each strategy and covers:

- 100 users racing for one seat: exactly one `201` and ninety-nine `409`s
- 150 random overlapping multi-seat requests: no seat is double-booked, every booking gets
  all its seats or none, and nothing deadlocks
- 20 concurrent retries with the same idempotency key: exactly one booking
- confirm and cancel racing on the same booking: the final state is always consistent
- an expired hold can be taken by someone else, and confirming the stale booking returns `410`
- the version fence rejects a writer whose Redis lease has expired

## Production notes
- Use Alembic migrations instead of `create_all`. Put real auth in place of `X-User-Id`.
- Put PgBouncer (transaction pooling) in front of PostgreSQL. `SET LOCAL` works with
  transaction pooling.
- For payments: authorise the card before confirming, and void the authorisation if the
  confirm returns `410`.
