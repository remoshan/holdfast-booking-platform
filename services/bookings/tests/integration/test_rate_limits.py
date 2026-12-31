"""Tests of the rate limits.

A request over a limit is refused with 429 and Retry-After until its window ends. While Redis is
unavailable, the limits that protect accounts refuse with 503 and the others let requests through.
"""

import asyncio
import hashlib
from dataclasses import replace
from datetime import timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from holdfast.bookings.api import rate_limits
from holdfast.bookings.core.rate_limits import RateLimit
from holdfast.bookings.main import create_app
from tests.support import NEW_PASSWORD, PASSWORD, WRONG_PASSWORD, At, Book, Factory, Json, log_in

pytestmark = pytest.mark.anyio


async def test_too_many_logins_for_one_email_are_refused_until_the_window_ends(
    anonymous_client: AsyncClient,
    create_user: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The correct password is refused too, so that a refusal reveals nothing about a guess.

    The log names the limit, not the email address.
    """
    await create_user("ada@example.com")
    _limit_to_two(monkeypatch, "LOGIN_PER_EMAIL")

    wrong = [await log_in(anonymous_client, "ada@example.com", WRONG_PASSWORD) for _ in range(2)]
    refused = await log_in(anonymous_client, "ada@example.com", PASSWORD)
    another_email = await log_in(anonymous_client, "bea@example.com", WRONG_PASSWORD)

    assert [response.status_code for response in wrong] == [401, 401]
    assert refused.status_code == 429
    assert 1 <= int(refused.headers["Retry-After"]) <= 15 * 60
    assert refused.headers["Content-Type"] == "application/problem+json"
    assert refused.json()["type"] == "about:blank"
    assert another_email.status_code == 401
    assert "A request over the test-LOGIN_PER_EMAIL limit was refused" in caplog.messages
    assert "ada@example.com" not in caplog.text


async def test_too_many_logins_from_one_client_are_refused_across_emails(
    app: FastAPI, anonymous_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit_to_two(monkeypatch, "LOGIN_PER_CLIENT")

    responses = [
        await log_in(anonymous_client, f"{name}@example.com", WRONG_PASSWORD)
        for name in ("ada", "bea", "cyd")
    ]
    async with _client_at(app, "10.0.0.2") as another_client:
        from_another_client = await log_in(another_client, "cyd@example.com", WRONG_PASSWORD)

    assert [response.status_code for response in responses] == [401, 401, 429]
    assert from_another_client.status_code == 401


async def test_the_addresses_of_one_ipv6_network_count_as_one_client(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One host can control a whole /64 and could send each attempt from another address."""
    _limit_to_two(monkeypatch, "LOGIN_PER_CLIENT")

    responses = []
    for address in ("2001:db8::1", "2001:db8::2", "2001:db8::3", "2001:db8:0:1::1"):
        async with _client_at(app, address) as client:
            responses.append(await log_in(client, "ada@example.com", WRONG_PASSWORD))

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


async def test_too_many_booking_requests_by_one_user_are_refused(
    book: Book,
    add_member: Factory,
    organisation: Json,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every request counts, whether it books or not. Each user has a separate limit."""
    member = await add_member(organisation["id"], "member")
    _limit_to_two(monkeypatch, "BOOKING_PER_USER")

    responses = [
        await book(start, end) for start, end in [("09:00", "10:00")] * 2 + [("11:00", "12:00")]
    ]
    by_another_member = await book("13:00", "14:00", headers=member["headers"])

    assert [response.status_code for response in responses] == [201, 409, 429]
    assert by_another_member.status_code == 201


async def test_too_many_password_changes_for_one_account_are_refused(
    anonymous_client: AsyncClient, user: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every attempt counts, which slows password guessing with a stolen access token."""
    _limit_to_two(monkeypatch, "PASSWORD_CHANGE_PER_USER")

    responses = [
        await anonymous_client.post(
            "/auth/password",
            json={"current_password": WRONG_PASSWORD, "new_password": NEW_PASSWORD},
            headers=user["headers"],
        )
        for _ in range(3)
    ]

    assert [response.status_code for response in responses] == [403, 403, 429]


async def test_too_many_verification_emails_for_one_account_are_refused(
    anonymous_client: AsyncClient,
    create_user: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user who registered another person's address must not be able to flood it with emails."""
    bea = await create_user("bea@example.com", verified=False)
    _limit_to_two(monkeypatch, "VERIFICATION_EMAIL_PER_USER")

    asked = [
        await anonymous_client.post("/auth/verification-email", headers=bea["headers"])
        for _ in range(3)
    ]

    assert [response.status_code for response in asked] == [204, 204, 429]


async def test_too_many_member_additions_by_one_user_are_refused(
    client: AsyncClient,
    organisation: Json,
    create_user: Factory,
    add_member: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every attempt counts, which limits how many registered addresses the responses can reveal.

    Each user has a separate limit.
    """
    admin = await add_member(organisation["id"], "admin")
    newcomer = await create_user("bea@example.com")
    _limit_to_two(monkeypatch, "MEMBER_ADDITION_PER_USER")
    members = f"/organisations/{organisation['id']}/members"

    responses = [
        await client.post(members, json={"email": email, "role": "member"})
        for email in (newcomer["email"], "nobody@example.com", "someone@example.com")
    ]
    by_another_admin = await client.post(
        members, json={"email": "someone@example.com", "role": "member"}, headers=admin["headers"]
    )

    assert [response.status_code for response in responses] == [201, 404, 429]
    assert by_another_admin.status_code == 404


async def test_too_many_member_additions_from_one_client_are_refused_across_users(
    client: AsyncClient,
    organisation: Json,
    add_member: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One client must not get a higher limit by registering several accounts."""
    admin = await add_member(organisation["id"], "admin")
    _limit_to_two(monkeypatch, "MEMBER_ADDITION_PER_CLIENT")

    responses = [
        await client.post(
            f"/organisations/{organisation['id']}/members",
            json={"email": "nobody@example.com", "role": "member"},
            headers=headers,
        )
        for headers in (None, admin["headers"], None)
    ]

    assert [response.status_code for response in responses] == [404, 404, 429]


async def test_too_many_organisations_by_one_user_are_refused(
    client: AsyncClient,
    create_user: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every attempt counts. Each user has a separate limit."""
    other = await create_user("bea@example.com")
    _limit_to_two(monkeypatch, "ORGANISATION_CREATION_PER_USER")

    responses = [
        await client.post("/organisations", json=_organisation(slug))
        for slug in ("acme-one", "acme-one", "acme-two")
    ]
    by_another_user = await client.post(
        "/organisations", json=_organisation("acme-two"), headers=other["headers"]
    )

    assert [response.status_code for response in responses] == [201, 409, 429]
    assert by_another_user.status_code == 201


async def test_too_many_organisations_from_one_client_are_refused_across_users(
    client: AsyncClient,
    create_user: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = await create_user("bea@example.com")
    _limit_to_two(monkeypatch, "ORGANISATION_CREATION_PER_CLIENT")

    responses = [
        await client.post("/organisations", json=_organisation(slug), headers=headers)
        for slug, headers in (("acme-one", None), ("acme-two", other["headers"]), ("acme-3", None))
    ]

    assert [response.status_code for response in responses] == [201, 201, 429]


async def test_too_many_locations_and_resources_by_one_user_are_refused(
    client: AsyncClient,
    organisation: Json,
    location: Json,
    location_request: Json,
    resource_request: Json,
    add_member: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Locations and resources share a limit. Each user has a separate one."""
    admin = await add_member(organisation["id"], "admin")
    _limit_to_two(monkeypatch, "SETUP_PER_USER")
    locations = f"/organisations/{organisation['id']}/locations"

    responses = [
        await client.post(locations, json=location_request),
        await client.post(f"{locations}/{location['id']}/resources", json=resource_request),
        await client.post(locations, json=location_request),
    ]
    made = (await client.get(locations)).json()["items"]
    by_another_admin = await client.post(locations, json=location_request, headers=admin["headers"])

    assert [response.status_code for response in responses] == [201, 201, 429]
    assert len(made) == 2
    assert by_another_admin.status_code == 201


async def test_too_many_locations_and_resources_from_one_client_are_refused_across_users(
    client: AsyncClient,
    organisation: Json,
    location: Json,
    location_request: Json,
    resource_request: Json,
    add_member: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await add_member(organisation["id"], "admin")
    _limit_to_two(monkeypatch, "SETUP_PER_CLIENT")
    locations = f"/organisations/{organisation['id']}/locations"

    responses = [
        await client.post(locations, json=location_request),
        await client.post(
            f"{locations}/{location['id']}/resources",
            json=resource_request,
            headers=admin["headers"],
        ),
        await client.post(locations, json=location_request),
    ]

    assert [response.status_code for response in responses] == [201, 201, 429]


async def test_too_many_refreshes_of_one_sign_in_are_refused(
    anonymous_client: AsyncClient, user: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each sign-in has a separate limit.

    A refused token stays unused, so it can be exchanged in the next window.
    """
    credentials = {"email": user["email"], "password": PASSWORD}
    other_sign_in = (await anonymous_client.post("/auth/login", json=credentials)).json()
    _limit_to_two(monkeypatch, "REFRESH_PER_SIGN_IN")
    refresh_token = user["refresh_token"]

    statuses = []
    for _ in range(3):
        response = await anonymous_client.post(
            "/auth/refresh", json={"refresh_token": refresh_token}
        )
        statuses.append(response.status_code)
        refresh_token = response.json().get("refresh_token", refresh_token)
    by_another_sign_in = await anonymous_client.post(
        "/auth/refresh", json={"refresh_token": other_sign_in["refresh_token"]}
    )
    monkeypatch.setattr(
        rate_limits,
        "REFRESH_PER_SIGN_IN",
        replace(rate_limits.REFRESH_PER_SIGN_IN, name="test-the-next-window"),
    )
    in_the_next_window = await anonymous_client.post(
        "/auth/refresh", json={"refresh_token": refresh_token}
    )

    assert statuses == [200, 200, 429]
    assert by_another_sign_in.status_code == 200
    assert in_the_next_window.status_code == 200


async def test_a_window_starts_at_its_first_hit_and_later_hits_do_not_extend_it(
    app: FastAPI,
) -> None:
    """Later hits do not extend the window, and a hit over the limit returns the time left in it."""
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
    """A plain hash is not enough: an attacker could hash a list of addresses and compare."""
    await log_in(anonymous_client, "ada@example.com", WRONG_PASSWORD)

    async with Redis.from_url(redis_url) as redis:
        keys = await redis.keys()

    identifying_values = [
        identifying_value
        for value in ("ada@example.com", "127.0.0.1")
        for identifying_value in (
            value.encode(),
            hashlib.sha256(value.encode()).hexdigest().encode(),
        )
    ]
    assert len(keys) == 2
    assert not [
        key for key in keys for identifying_value in identifying_values if identifying_value in key
    ]


async def test_without_redis_only_the_limits_that_protect_accounts_refuse_requests(
    app: FastAPI,
    user: Json,
    organisation: Json,
    resource: Json,
    location_request: Json,
    at: At,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An outage of Redis must not speed up password guessing, account discovery or email flooding.

    Booking, creating organisations, locations and resources, and refreshing tokens must continue.
    """
    # Nothing listens on port 1, so every connection is refused.
    without_redis = create_app(
        app.state.settings.model_copy(update={"redis_url": "redis://127.0.0.1:1/0"})
    )

    async with (
        without_redis.router.lifespan_context(without_redis),
        _client_at(without_redis, "127.0.0.1") as client,
    ):
        logging_in = await log_in(client, user["email"], PASSWORD)
        registering = await client.post(
            "/auth/register", json={"email": "bea@example.com", "password": PASSWORD}
        )
        booking = await client.post(
            f"/organisations/{organisation['id']}/resources/{resource['id']}/bookings",
            json={"start": at("09:00"), "end": at("10:00")},
            headers=user["headers"],
        )
        adding_a_member = await client.post(
            f"/organisations/{organisation['id']}/members",
            json={"email": "bea@example.com", "role": "member"},
            headers=user["headers"],
        )
        changing_the_password = await client.post(
            "/auth/password",
            json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
            headers=user["headers"],
        )
        asking_for_a_link = await client.post("/auth/verification-email", headers=user["headers"])
        creating = await client.post(
            "/organisations",
            json={"name": "Beta", "slug": "beta", "currency": "EUR"},
            headers=user["headers"],
        )
        setting_up = await client.post(
            f"/organisations/{organisation['id']}/locations",
            json=location_request,
            headers=user["headers"],
        )
        refreshing = await client.post(
            "/auth/refresh", json={"refresh_token": user["refresh_token"]}
        )

    refused = (
        logging_in,
        registering,
        adding_a_member,
        changing_the_password,
        asking_for_a_link,
    )
    assert [response.status_code for response in refused] == [503] * len(refused)
    assert logging_in.headers["Retry-After"] == "5"
    let_through = (booking, creating, setting_up, refreshing)
    assert [response.status_code for response in let_through] == [201, 201, 201, 200]
    assert "count a hit on the login-client limit; refusing it" in caplog.text
    assert "count a hit on the booking-user limit; letting it through" in caplog.text
    assert "count a hit on the member-addition-client limit; refusing it" in caplog.text


def _organisation(slug: str) -> Json:
    return {"name": "Acme", "slug": slug, "currency": "EUR"}


def _limit_to_two(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    """Lower the limit to two hits, under a new name so that earlier hits do not count."""
    monkeypatch.setattr(
        rate_limits, limit, replace(getattr(rate_limits, limit), name=f"test-{limit}", hits=2)
    )


def _client_at(app: FastAPI, address: str) -> AsyncClient:
    """Return a client whose requests come from the address."""
    transport = ASGITransport(app=app, client=(address, 123))
    return AsyncClient(transport=transport, base_url="http://test")
