from fastapi import Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm.exc import StaleDataError


class DomainError(Exception):
    status_code = status.HTTP_400_BAD_REQUEST
    code = "bad_request"

    def __init__(self, message: str, **details) -> None:
        super().__init__(message)
        self.message = message
        self.details = details


class NotFound(DomainError):
    status_code = status.HTTP_404_NOT_FOUND
    code = "not_found"


class SeatsUnavailable(DomainError):
    status_code = status.HTTP_409_CONFLICT
    code = "seats_unavailable"


class LockContention(DomainError):
    status_code = status.HTTP_409_CONFLICT
    code = "lock_contention"


class InvalidState(DomainError):
    status_code = status.HTTP_409_CONFLICT
    code = "invalid_state"


class HoldExpired(DomainError):
    status_code = status.HTTP_410_GONE
    code = "hold_expired"


class Forbidden(DomainError):
    status_code = status.HTTP_403_FORBIDDEN
    code = "forbidden"


# PostgreSQL SQLSTATEs that mean "lost a concurrency race, safe to retry".
_RETRYABLE_SQLSTATES = {
    "55P03": "lock_not_available",  # lock_timeout / NOWAIT
    "40P01": "deadlock_detected",
    "40001": "serialization_failure",
}


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = exc.orig
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


async def domain_error_handler(_: Request, exc: DomainError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "message": exc.message, **exc.details},
    )


async def stale_data_handler(_: Request, exc: StaleDataError) -> JSONResponse:
    # Optimistic version check failed: another writer changed the seat concurrently.
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={"error": "concurrent_modification", "message": "Seat changed concurrently, please retry"},
    )


async def dbapi_error_handler(_: Request, exc: DBAPIError) -> JSONResponse:
    state = _sqlstate(exc)
    if state in _RETRYABLE_SQLSTATES:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": "lock_contention", "message": "Seats are busy, please retry", "sqlstate": state},
        )
    raise exc
