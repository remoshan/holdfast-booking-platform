"""Helpers of the booking service's tests: types, credentials and requests."""

from collections.abc import Awaitable, Callable, Coroutine
from datetime import date, datetime
from typing import Any

from httpx import AsyncClient, Response

from holdfast.bookings.domain.periods import Period
from holdfast.messaging.records import JobRecord

type Json = dict[str, Any]
# The functions that the fixtures return.
type Create = Callable[[str, Json], Awaitable[Json]]
type Factory = Callable[..., Awaitable[Json]]
type AddMembers = Callable[[int], Awaitable[list[dict[str, str]]]]
type VerificationLink = Callable[[str], Awaitable[str]]
type At = Callable[..., str]
type Book = Callable[..., Coroutine[Any, Any, Response]]
type Pay = Callable[..., Coroutine[Any, Any, Response]]
type Receive = Callable[[str, Json, datetime], Awaitable[None]]
type Settle = Callable[..., Awaitable[bool]]
type StoredJobs = Callable[[], Awaitable[list[JobRecord]]]
type Published = Callable[[], Awaitable[list[tuple[str, Json]]]]
type WaitForBlockedQueries = Callable[..., Awaitable[None]]
type LocalTime = Callable[[date, str], datetime]
type LocalPeriod = Callable[[date, str, str], Period]

JWT_SECRET = "a-secret-used-only-by-the-test-suite"
# The password of every user that the `create_user` fixture registers.
PASSWORD = "correct horse battery staple"
WRONG_PASSWORD = "not the password at all"
NEW_PASSWORD = "a brand new passphrase"


async def log_in(client: AsyncClient, email: str, password: str) -> Response:
    return await client.post("/auth/login", json={"email": email, "password": password})


def booking_path(booking: Json) -> str:
    return f"/organisations/{booking['organisation_id']}/bookings/{booking['id']}"
