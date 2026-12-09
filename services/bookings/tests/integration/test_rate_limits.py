"""Rate limits: too many attempts to register or log in from one client, or to log in to one
account, and too many booking requests by one member, are refused with 429 and Retry-After until
their window ends; and while Redis cannot count, logging in and registering are refused with 503,
and booking goes on unlimited."""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from redis.asyncio import Redis

from holdfast.bookings.api import rate_limits
from holdfast.bookings.core.config import ApiSettings
from holdfast.bookings.core.rate_limits import RateLimit
from holdfast.bookings.main import create_app

pytestmark = pytest.mark.anyio

type Json = dict[str, Any]

JWT_SECRET = "a-secret-used-only-by-the-test-suite"
"""The suite's, so that a user it signed in is signed in on an app of the test's own too."""
PASSWORD = "correct horse battery staple"
WRONG_PASSWORD = "not the password at all"


async def test_too_many_logins_for_one_email_are_refused_until_the_window_ends(
    anonymous_client: AsyncClient,
    create_user: Callable[..., Awaitable[Json]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The right password is refused as well, so that a refusal tells a guesser nothing."""
    await create_user("ada@example.com")
    _limit_to_two(monkeypatch, "LOGIN_PER_EMAIL")

    wrong = [await _log_in(anonymous_client, "ada@example.com", WRONG_PASSWORD) for _ in range(2)]
    refused = await _log_in(anonymous_client, "ada@example.com", PASSWORD)
    another_email = await _log_in(anonymous_client, "bea@example.com", WRONG_PASSWORD)

    assert [response.status_code for response in wrong] == [401, 401]
    assert refused.status_code == 429
    assert 1 <= int(refused.headers["Retry-After"]) <= 15 * 60
    assert refused.headers["Content-Type"] == "application/problem+json"
    assert refused.json()["type"] == "about:blank"
    assert another_email.status_code == 401


async def test_too_many_logins_from_one_client_are_refused_whatever_the_email(
    app: FastAPI, anonymous_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit_to_two(monkeypatch, "LOGIN_PER_CLIENT")

    responses = [
        await _log_in(anonymous_client, f"{name}@example.com", WRONG_PASSWORD)
        for name in ("ada", "bea", "cyd")
    ]
    async with _client_at(app, "10.0.0.2") as another_client:
        from_another_client = await _log_in(another_client, "cyd@example.com", WRONG_PASSWORD)

    assert [response.status_code for response in responses] == [401, 401, 429]
    assert from_another_client.status_code == 401


async def test_the_addresses_of_one_ipv6_network_count_as_one_client(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One host can hold a whole /64, and could otherwise send each attempt from a new address."""
    _limit_to_two(monkeypatch, "LOGIN_PER_CLIENT")

    responses = []
    for address in ("2001:db8::1", "2001:db8::2", "2001:db8::3", "2001:db8:0:1::1"):
        async with _client_at(app, address) as client:
            responses.append(await _log_in(client, "ada@example.com", WRONG_PASSWORD))

    assert [response.status_code for response in responses] == [401, 401, 429, 401]


async def test_too_many_registrations_from_one_client_are_refused(
    anonymous_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit_to_two(monkeypatch, "REGISTRATION_PER_CLIENT")

    responses = [
        await anonymous_client.post(
            "/auth/register", json={"email": f"{name}@example.com", "password": PASSWORD}
        )
        for name in ("ada", "bea", "cyd")
    ]

    assert [response.status_code for response in responses] == [201, 201, 429]


async def test_too_many_booking_requests_by_one_member_are_refused(
    book: Callable[..., Awaitable[Response]],
    add_member: Callable[..., Awaitable[Json]],
    organisation: Json,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every request counts, whether it books or not, and another member's count apart."""
    member = await add_member(organisation["id"], "member")
    _limit_to_two(monkeypatch, "BOOKING_PER_MEMBER")

    responses = [
        await book(start, end) for start, end in [("09:00", "10:00")] * 2 + [("11:00", "12:00")]
    ]
    by_another_member = await book("13:00", "14:00", headers=member["headers"])

    assert [response.status_code for response in responses] == [201, 409, 429]
    assert by_another_member.status_code == 201


async def test_a_window_starts_at_its_first_hit_and_ends_on_time_however_many_hits_follow(
    app: FastAPI,
) -> None:
    """Later hits do not push the window's end back, and a hit over the limit is told the time
    left in the window, not the whole window."""
    limit = RateLimit("test-fixed-window", hits=2, window=timedelta(seconds=2), fails_open=False)

    first = await app.state.rate_limiter.hit(limit, "a key")
    await asyncio.sleep(1.2)
    second = await app.state.rate_limiter.hit(limit, "a key")
    over = await app.state.rate_limiter.hit(limit, "a key")
    await asyncio.sleep(1.2)
    in_the_next_window = await app.state.rate_limiter.hit(limit, "a key")

    assert (first, second, in_the_next_window) == (None, None, None)
    assert timedelta(0) < over < timedelta(seconds=1)


async def test_redis_holds_no_email_address_and_no_client_address(
    anonymous_client: AsyncClient, redis_url: str
) -> None:
    """Nor their plain hashes, which a list of addresses could be matched against."""
    await _log_in(anonymous_client, "ada@example.com", WRONG_PASSWORD)

    async with Redis.from_url(redis_url) as redis:
        keys = await redis.keys()

    giveaways = [
        giveaway
        for value in ("ada@example.com", "127.0.0.1")
        for giveaway in (value.encode(), hashlib.sha256(value.encode()).hexdigest().encode())
    ]
    assert len(keys) == 2
    assert not [key for key in keys for giveaway in giveaways if giveaway in key]


async def test_while_redis_cannot_count_logging_in_and_registering_are_refused_and_booking_goes_on(
    database_url: str,
    user: Json,
    organisation: Json,
    resource: Json,
    at: Callable[..., str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Password guessing must not speed up while Redis is away, and booking must not stop."""
    # Nothing listens on port 1, so every connection attempt fails at once.
    app = create_app(
        ApiSettings(
            database_url=database_url, jwt_secret=JWT_SECRET, redis_url="redis://127.0.0.1:1/0"
        )
    )

    async with app.router.lifespan_context(app), _client_at(app, "127.0.0.1") as client:
        logging_in = await _log_in(client, user["email"], PASSWORD)
        registering = await client.post(
            "/auth/register", json={"email": "bea@example.com", "password": PASSWORD}
        )
        booking = await client.post(
            f"/organisations/{organisation['id']}/resources/{resource['id']}/bookings",
            json={"start": at("09:00"), "end": at("10:00")},
            headers=user["headers"],
        )

    assert [response.status_code for response in (logging_in, registering)] == [503, 503]
    assert logging_in.headers["Retry-After"] == "5"
    assert booking.status_code == 201
    assert "count a hit on the login-client limit; refusing it" in caplog.text
    assert "count a hit on the booking-member limit; letting it through" in caplog.text


def _limit_to_two(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    """Two hits a window, under a name of the test's own, so that no earlier hit counts."""
    monkeypatch.setattr(
        rate_limits, limit, replace(getattr(rate_limits, limit), name=f"test-{limit}", hits=2)
    )


def _client_at(app: FastAPI, address: str) -> AsyncClient:
    """A client whose requests come from the address."""
    transport = ASGITransport(app=app, client=(address, 123))
    return AsyncClient(transport=transport, base_url="http://test")


async def _log_in(client: AsyncClient, email: str, password: str) -> Response:
    return await client.post("/auth/login", json={"email": email, "password": password})
