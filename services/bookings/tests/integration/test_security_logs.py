"""Tests of the security events in the log.

The lines name users and sign-ins by id, and the client that sent the request. They must never
contain an email address or a password.
"""

import json
import logging
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from holdfast.bookings.core.security import hash_random_token
from holdfast.bookings.repositories import refresh_tokens
from holdfast.observability.logs import JsonFormatter
from tests.support import (
    NEW_PASSWORD,
    PASSWORD,
    WRONG_PASSWORD,
    Factory,
    Json,
    VerificationLink,
    log_in,
)

pytestmark = pytest.mark.anyio

AUTH = "holdfast.bookings.services.auth"


@pytest.fixture(autouse=True)
def capture_info(caplog: pytest.LogCaptureFixture) -> None:
    """Capture the INFO lines of every logger, so that the tests search all of them for secrets."""
    caplog.set_level(logging.INFO)


async def test_a_failed_login_names_the_user_but_never_the_email_or_the_password(
    anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    await log_in(anonymous_client, user["email"], WRONG_PASSWORD)
    await log_in(anonymous_client, "bea@example.com", WRONG_PASSWORD)

    assert _events(caplog) == [
        ("WARNING", f"Login failed for user {user['id']}: wrong password"),
        ("WARNING", "Login failed: no account has the email given"),
    ]
    _assert_never_logged(caplog, user["email"], "bea@example.com", WRONG_PASSWORD)


async def test_a_security_line_names_the_client_of_its_request(
    anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    """The access log omits a client that disconnects before the response starts.

    The security line must therefore name the client itself.
    """
    # Formats each line when it is written, as in production, while the request's context is set.
    caplog.handler.setFormatter(JsonFormatter())

    await log_in(anonymous_client, user["email"], WRONG_PASSWORD)

    lines = [json.loads(text) for text in caplog.text.splitlines()]
    [failed] = [line for line in lines if line["logger"] == AUTH]
    assert (failed["message"], failed["client"]) == (
        f"Login failed for user {user['id']}: wrong password",
        "127.0.0.1",
    )


async def test_a_login_names_the_user_and_the_sign_in_it_starts(
    app: FastAPI, anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    tokens = (await log_in(anonymous_client, user["email"], PASSWORD)).json()

    sign_in = await _sign_in_of(app, tokens["refresh_token"])
    assert _events(caplog) == [("INFO", f"User {user['id']} logged in, starting sign-in {sign_in}")]
    _assert_never_logged(caplog, user["email"], PASSWORD)


async def test_reusing_a_refresh_token_names_the_sign_in_it_ends(
    app: FastAPI, anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    """A refresh token is single-use, so a second use means that it was probably copied.

    The event is logged as a warning, so that alerts can detect it.
    """
    used_token = user["refresh_token"]
    sign_in = await _sign_in_of(app, used_token)

    await anonymous_client.post("/auth/refresh", json={"refresh_token": used_token})
    replayed = await anonymous_client.post("/auth/refresh", json={"refresh_token": used_token})

    assert replayed.status_code == 401
    assert _events(caplog) == [
        (
            "WARNING",
            f"A used refresh token was sent again: sign-in {sign_in} of user {user['id']} is ended",
        )
    ]


async def test_logging_out_with_a_used_refresh_token_counts_as_reuse(
    app: FastAPI, anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    """The sign-in ends, but the log must report the reuse of a token rather than a logout."""
    used_token = user["refresh_token"]
    sign_in = await _sign_in_of(app, used_token)

    latest = (
        await anonymous_client.post("/auth/refresh", json={"refresh_token": used_token})
    ).json()
    await anonymous_client.post("/auth/logout", json={"refresh_token": used_token})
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


async def test_a_refresh_token_refused_after_logging_out_is_not_logged_as_reuse(
    app: FastAPI, anonymous_client: AsyncClient, user: Json, caplog: pytest.LogCaptureFixture
) -> None:
    """The token was never exchanged, so its refusal does not indicate a copy."""
    token = user["refresh_token"]
    sign_in = await _sign_in_of(app, token)

    await anonymous_client.post("/auth/logout", json={"refresh_token": token})
    refused = await anonymous_client.post("/auth/refresh", json={"refresh_token": token})

    assert refused.status_code == 401
    assert _events(caplog) == [("INFO", f"User {user['id']} logged out of sign-in {sign_in}")]


async def test_verifying_an_email_address_names_the_user_once(
    anonymous_client: AsyncClient,
    create_user: Factory,
    verification_link: VerificationLink,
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
        ("INFO", f"User {user['id']} changed their password; all of their sign-ins were ended"),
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


async def _sign_in_of(app: FastAPI, refresh_token: str) -> UUID | None:
    async with app.state.sessions() as session:
        return await refresh_tokens.find_family_id(session, hash_random_token(refresh_token))
