"""Security events: each login, failed or not, registration, verified email address, logout,
password change and reuse of a spent refresh token leaves a log line that names users and sign-ins
by id, and never an email address or a password, and that names the client of its request."""

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response

from holdfast.bookings.core.security import hash_random_token
from holdfast.bookings.repositories import refresh_tokens
from holdfast.observability.logs import JsonFormatter

pytestmark = pytest.mark.anyio

type Json = dict[str, Any]
type Factory = Callable[..., Awaitable[Json]]

AUTH = "holdfast.bookings.services.auth"
PASSWORD = "correct horse battery staple"
WRONG_PASSWORD = "not the password at all"
NEW_PASSWORD = "a brand new passphrase"


@pytest.fixture(autouse=True)
def capture_info(caplog: pytest.LogCaptureFixture) -> None:
    """Every logger's INFO lines, so that no line anywhere can hold an email or password
    unseen."""
    caplog.set_level(logging.INFO)


async def test_a_failed_login_names_the_user_but_never_the_email_or_the_password(
    anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    await _log_in(anonymous_client, user["email"], WRONG_PASSWORD)
    await _log_in(anonymous_client, "bea@example.com", WRONG_PASSWORD)

    assert _events(caplog) == [
        ("WARNING", f"Login failed for user {user['id']}: wrong password"),
        ("WARNING", "Login failed: no account has the email given"),
    ]
    _assert_never_logged(caplog, user["email"], "bea@example.com", WRONG_PASSWORD)


async def test_a_security_line_names_the_client_of_its_request(
    anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    """So that it says where the request came from even when uvicorn writes no access line, as for
    a client that hangs up before its answer starts."""
    # Formatted as each line is written, as in production, while the request is in hand.
    caplog.handler.setFormatter(JsonFormatter())

    await _log_in(anonymous_client, user["email"], WRONG_PASSWORD)

    lines = [json.loads(text) for text in caplog.text.splitlines()]
    [failed] = [line for line in lines if line["logger"] == AUTH]
    assert (failed["message"], failed["client"]) == (
        f"Login failed for user {user['id']}: wrong password",
        "127.0.0.1",
    )


async def test_a_login_names_the_user_and_the_sign_in_it_starts(
    app: FastAPI, anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    tokens = (await _log_in(anonymous_client, user["email"], PASSWORD)).json()

    sign_in = await _sign_in_of(app, tokens["refresh_token"])
    assert _events(caplog) == [("INFO", f"User {user['id']} logged in, starting sign-in {sign_in}")]
    _assert_never_logged(caplog, user["email"], PASSWORD)


async def test_a_used_refresh_token_sent_again_names_the_sign_in_it_ends(
    app: FastAPI, anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    """Only the sign-in's owner and whoever copied its token hold it, so one of them is not the
    other: alerting should hear of it."""
    spent = user["refresh_token"]
    sign_in = await _sign_in_of(app, spent)

    await anonymous_client.post("/auth/refresh", json={"refresh_token": spent})
    replayed = await anonymous_client.post("/auth/refresh", json={"refresh_token": spent})

    assert replayed.status_code == 401
    assert _events(caplog) == [
        (
            "WARNING",
            f"A used refresh token was sent again: sign-in {sign_in} of user {user['id']} is ended",
        )
    ]


async def test_a_used_refresh_token_sent_to_log_out_is_taken_for_a_copy(
    app: FastAPI, anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    """The sign-in ends all the same, but the line must not credit its owner with logging out."""
    spent = user["refresh_token"]
    sign_in = await _sign_in_of(app, spent)

    latest = (await anonymous_client.post("/auth/refresh", json={"refresh_token": spent})).json()
    await anonymous_client.post("/auth/logout", json={"refresh_token": spent})
    ended = await anonymous_client.post(
        "/auth/refresh", json={"refresh_token": latest["refresh_token"]}
    )

    assert ended.status_code == 401
    assert _events(caplog) == [
        (
            "WARNING",
            f"A used refresh token was sent again: sign-in {sign_in} of user {user['id']} is ended",
        )
    ]


async def test_a_refresh_token_refused_after_logging_out_raises_no_alarm(
    app: FastAPI, anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    """A token that was never used shows no copy, as when a client missed that it logged out."""
    token = user["refresh_token"]
    sign_in = await _sign_in_of(app, token)

    await anonymous_client.post("/auth/logout", json={"refresh_token": token})
    refused = await anonymous_client.post("/auth/refresh", json={"refresh_token": token})

    assert refused.status_code == 401
    assert _events(caplog) == [("INFO", f"User {user['id']} logged out of sign-in {sign_in}")]


async def test_verifying_an_email_address_names_the_user_once(
    anonymous_client: AsyncClient,
    create_user: Factory,
    verification_link: Callable[[str], Awaitable[str]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    bea = await create_user("bea@example.com", verified=False)
    link = await verification_link("bea@example.com")
    caplog.clear()

    for _ in range(2):
        await anonymous_client.get(link)

    assert _events(caplog) == [("INFO", f"User {bea['id']} verified their email address")]


async def test_registering_changing_a_password_and_logging_out_everywhere_name_the_user(
    anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    registered = await anonymous_client.post(
        "/auth/register", json={"email": "bea@example.com", "password": PASSWORD}
    )
    for current_password in (WRONG_PASSWORD, PASSWORD):
        await anonymous_client.post(
            "/auth/password",
            json={"current_password": current_password, "new_password": NEW_PASSWORD},
            headers=user["headers"],
        )
    await anonymous_client.post("/auth/logout-all", headers=user["headers"])

    assert _events(caplog) == [
        ("INFO", f"User {registered.json()['id']} registered"),
        ("WARNING", f"Password change refused for user {user['id']}: wrong current password"),
        ("INFO", f"User {user['id']} changed their password, ending every sign-in of theirs"),
        ("INFO", f"User {user['id']} logged out everywhere"),
    ]
    _assert_never_logged(caplog, "bea@example.com", PASSWORD, WRONG_PASSWORD, NEW_PASSWORD)


def _events(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    return [
        (record.levelname, record.getMessage()) for record in caplog.records if record.name == AUTH
    ]


def _assert_never_logged(caplog: pytest.LogCaptureFixture, *secrets: str) -> None:
    for secret in secrets:
        assert secret.casefold() not in caplog.text.casefold()


async def _log_in(client: AsyncClient, email: str, password: str) -> Response:
    return await client.post("/auth/login", json={"email": email, "password": password})


async def _sign_in_of(app: FastAPI, refresh_token: str) -> UUID | None:
    async with app.state.sessions() as session:
        return await refresh_tokens.family_of(session, hash_random_token(refresh_token))
