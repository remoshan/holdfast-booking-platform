"""Every error leaves the API as an RFC 9457 problem details document, except /health's own 503."""

import logging
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

from fastapi import Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException

from holdfast.bookings.api.security_headers import SECURITY_HEADERS
from holdfast.bookings.domain.errors import (
    AuthenticationError,
    BookingConflictError,
    ConflictError,
    DomainError,
    EmailNotVerifiedError,
    IdempotencyKeyReusedError,
    InvalidBookingError,
    NotFoundError,
    PermissionDeniedError,
    TooManyBookingsError,
)

PROBLEM_MEDIA_TYPE = "application/problem+json"
_DOCUMENTATION_URL = "https://github.com/remoshan/holdfast-booking-platform#"

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ProblemType:
    """A problem with its own documented meaning, beyond what the HTTP status says."""

    uri: str
    title: str


VALIDATION_ERROR = ProblemType(f"{_DOCUMENTATION_URL}validation-error", "Invalid request")
INVALID_BOOKING = ProblemType(f"{_DOCUMENTATION_URL}invalid-booking", "Booking rule broken")
BOOKING_CONFLICT = ProblemType(f"{_DOCUMENTATION_URL}booking-conflict", "Resource already booked")
TOO_MANY_BOOKINGS = ProblemType(
    f"{_DOCUMENTATION_URL}too-many-bookings", "Too many upcoming bookings"
)
IDEMPOTENCY_KEY_REUSED = ProblemType(
    f"{_DOCUMENTATION_URL}idempotency-key-reused", "Idempotency key reused"
)
EMAIL_NOT_VERIFIED = ProblemType(
    f"{_DOCUMENTATION_URL}email-not-verified", "Email address not verified"
)

# None means "about:blank": the HTTP status alone describes the problem.
_DOMAIN_PROBLEMS: Mapping[type[DomainError], tuple[int, ProblemType | None]] = {
    AuthenticationError: (status.HTTP_401_UNAUTHORIZED, None),
    PermissionDeniedError: (status.HTTP_403_FORBIDDEN, None),
    EmailNotVerifiedError: (status.HTTP_403_FORBIDDEN, EMAIL_NOT_VERIFIED),
    NotFoundError: (status.HTTP_404_NOT_FOUND, None),
    ConflictError: (status.HTTP_409_CONFLICT, None),
    BookingConflictError: (status.HTTP_409_CONFLICT, BOOKING_CONFLICT),
    TooManyBookingsError: (status.HTTP_409_CONFLICT, TOO_MANY_BOOKINGS),
    InvalidBookingError: (status.HTTP_422_UNPROCESSABLE_CONTENT, INVALID_BOOKING),
    IdempotencyKeyReusedError: (status.HTTP_422_UNPROCESSABLE_CONTENT, IDEMPOTENCY_KEY_REUSED),
}

_UNAVAILABLE_SQLSTATE_CLASSES = frozenset({"08", "53", "57"})
"""Postgres error classes that say the database could not serve a request, not that the request
was wrong: connection exceptions, insufficient resources such as too many connections, and
operator intervention, a statement cancelled at its statement_timeout among them."""

type ProblemHandler = Callable[[Request, Any], Coroutine[Any, Any, Response]]


class Problem(BaseModel):
    """An RFC 9457 problem details document."""

    type: str
    title: str
    status: int
    detail: str
    instance: str
    errors: list[dict[str, str]] | None = None


PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    status_range: {
        "description": description,
        "content": {PROBLEM_MEDIA_TYPE: {"schema": Problem.model_json_schema()}},
    }
    for status_range, description in (("4XX", "Client error"), ("5XX", "Server error"))
}


def _problem_response(
    request: Request,
    status_code: int,
    detail: str,
    problem_type: ProblemType | None = None,
    errors: list[dict[str, str]] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    problem = Problem(
        type=problem_type.uri if problem_type else "about:blank",
        title=problem_type.title if problem_type else HTTPStatus(status_code).phrase,
        status=status_code,
        detail=detail,
        instance=request.url.path,
        errors=errors,
    )
    return JSONResponse(
        problem.model_dump(exclude_none=True),
        status_code=status_code,
        headers=headers,
        media_type=PROBLEM_MEDIA_TYPE,
    )


async def http_problem(request: Request, error: HTTPException) -> Response:
    return _problem_response(request, error.status_code, str(error.detail), headers=error.headers)


async def _validation_problem(request: Request, error: RequestValidationError) -> Response:
    errors = [_field_error(field_error) for field_error in error.errors()]
    return _problem_response(
        request,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "One or more fields are invalid.",
        VALIDATION_ERROR,
        errors,
    )


def _domain_problem(status_code: int, problem_type: ProblemType | None) -> ProblemHandler:
    # RFC 9110 requires every 401 to name the authentication scheme the client should use.
    headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None

    async def handle(request: Request, error: DomainError) -> Response:
        return _problem_response(request, status_code, str(error), problem_type, headers=headers)

    return handle


async def _unexpected_problem(request: Request, error: Exception) -> Response:
    # The traceback goes to the log, from within the request's span, so that its line names the
    # request's trace; the client learns nothing about the internals.
    logger.error("An unexpected error ended the request", exc_info=error)
    # Starlette sends this response from outside the app's middleware, so it carries the
    # security headers itself.
    return _problem_response(
        request,
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        "An unexpected error occurred.",
        headers=SECURITY_HEADERS,
    )


async def _database_problem(request: Request, error: Exception) -> Response:
    """While the database is away, overloaded or too slow, a request fails as a 503 its client can
    retry, logged in one line. Any other database error is a bug, and goes on as it is, to the
    500 handler and the request's span. An OSError here comes from the database's connection:
    the one other service a request reaches is Redis, whose errors the rate limiter handles."""
    if not _database_unavailable(error):
        raise error
    # With its type, since a timeout's message is empty.
    logger.warning("The database could not serve the request (%s): %s", type(error).__name__, error)
    return _problem_response(
        request,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "Unavailable for a moment. Try again once the seconds in Retry-After have passed.",
        headers={"Retry-After": "5"},
    )


def _database_unavailable(error: Exception) -> bool:
    if isinstance(error, OSError | PoolTimeoutError):
        return True
    if isinstance(error, DBAPIError):
        # SQLAlchemy marks the error of a connection that has gone as invalidating it.
        sqlstate = getattr(error.orig, "sqlstate", None) or ""
        return error.connection_invalidated or sqlstate[:2] in _UNAVAILABLE_SQLSTATE_CLASSES
    return False


def _field_error(error: Mapping[str, Any]) -> dict[str, str]:
    """Point at the invalid input: a JSON pointer into the body, or a parameter or header name."""
    source, *path = error["loc"]
    if error["type"] == "json_invalid":
        path = []  # How far the body could be read as JSON, not a place in it.
    elif path[-1:] == ["[key]"] and error["type"] in {"enum", "string_unicode"}:
        path.pop()  # Pydantic's mark for an invalid key. A field of that name has other errors.
    cause = error.get("ctx", {}).get("error")
    detail = str(cause) if error["type"] == "value_error" and cause else error["msg"]
    if source == "body":
        return {"detail": detail, "pointer": "#" + "".join(f"/{_escape(part)}" for part in path)}
    return {"detail": detail, "header" if source == "header" else "parameter": str(path[0])}


def _escape(part: object) -> str:
    """Escape a JSON pointer segment as RFC 6901 requires."""
    return str(part).replace("~", "~0").replace("/", "~1")


PROBLEM_HANDLERS: dict[int | type[Exception], ProblemHandler] = {
    HTTPException: http_problem,
    RequestValidationError: _validation_problem,
    **{
        error_type: _domain_problem(status_code, problem_type)
        for error_type, (status_code, problem_type) in _DOMAIN_PROBLEMS.items()
    },
    OSError: _database_problem,
    SQLAlchemyError: _database_problem,
    Exception: _unexpected_problem,
}
