import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from argon2 import PasswordHasher, profiles
from fastapi import FastAPI, status
from httpx import AsyncClient
from sqlalchemy import select, update

from holdfast.bookings.core import security
from holdfast.bookings.core.security import SIGN_IN_LIFETIME, hash_random_token, verify_password
from holdfast.bookings.repositories import users
from holdfast.bookings.repositories.records import RefreshTokenRecord
from holdfast.bookings.services import auth

pytestmark = pytest.mark.anyio

type Json = dict[str, Any]
type Factory = Callable[..., Awaitable[Json]]

PASSWORD = "correct horse battery staple"
NEW_PASSWORD = "a brand new passphrase"


async def test_register(anonymous_client: AsyncClient) -> None:
    response = await anonymous_client.post(
        "/auth/register", json={"email": "Ada@Example.com", "password": PASSWORD}
    )

    assert response.status_code == status.HTTP_201_CREATED
    account = response.json()
    assert account["email"] == "ada@example.com"
    assert set(account) == {"id", "email", "created_at", "email_verified_at"}
    assert account["email_verified_at"] is None


async def test_register_rejects_an_email_already_in_use(
    anonymous_client: AsyncClient, user: Json
) -> None:
    response = await anonymous_client.post(
        "/auth/register", json={"email": "ADA@example.com", "password": PASSWORD}
    )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["detail"] == "The email ada@example.com is already in use."


@pytest.mark.parametrize(
    ("body", "pointer"),
    [
        ({"email": "not-an-email", "password": PASSWORD}, "#/email"),
        ({"email": "ada@example.com", "password": "eleven-char"}, "#/password"),
        ({"email": "ada@example.com", "password": "x" * 129}, "#/password"),
    ],
)
async def test_register_validates_fields(
    anonymous_client: AsyncClient, body: Json, pointer: str
) -> None:
    response = await anonymous_client.post("/auth/register", json=body)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert [error["pointer"] for error in response.json()["errors"]] == [pointer]


async def test_log_in(anonymous_client: AsyncClient, user: Json) -> None:
    response = await anonymous_client.post(
        "/auth/login", json={"email": "ADA@example.com", "password": PASSWORD}
    )

    assert response.status_code == status.HTTP_200_OK
    tokens = response.json()
    assert tokens["token_type"] == "bearer"
    assert tokens["expires_in"] == 15 * 60
    assert tokens["access_token"]
    assert tokens["refresh_token"]
    assert response.headers["Cache-Control"] == "no-store"


async def test_logging_in_rehashes_a_password_hashed_with_other_settings(
    app: FastAPI, anonymous_client: AsyncClient, user: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As the first login after Argon2's settings change does. The new hash lets its user in
    too."""
    changed = PasswordHasher.from_parameters(replace(profiles.CHEAPEST, time_cost=2))
    monkeypatch.setattr(security, "_password_hasher", changed)
    credentials = {"email": user["email"], "password": PASSWORD}

    logins = [await anonymous_client.post("/auth/login", json=credentials) for _ in range(2)]

    async with app.state.sessions() as session:
        stored = await users.password_hash_of(session, UUID(user["id"]))
    assert [login.status_code for login in logins] == [200, 200]
    assert not changed.check_needs_rehash(stored)


@pytest.mark.parametrize(
    "credentials",
    [
        {"email": "ada@example.com", "password": "not the right password"},
        {"email": "nobody@example.com", "password": PASSWORD},
    ],
)
async def test_log_in_rejects_wrong_credentials_without_saying_which_part(
    anonymous_client: AsyncClient, user: Json, credentials: Json
) -> None:
    response = await anonymous_client.post("/auth/login", json=credentials)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert response.json()["detail"] == "The email or password is incorrect."


async def test_refresh_replaces_both_tokens(anonymous_client: AsyncClient, user: Json) -> None:
    response = await anonymous_client.post(
        "/auth/refresh", json={"refresh_token": user["refresh_token"]}
    )

    assert response.status_code == status.HTTP_200_OK
    tokens = response.json()
    assert tokens["refresh_token"] != user["refresh_token"]
    me = await anonymous_client.get(
        "/users/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert me.json()["id"] == user["id"]


async def test_reusing_a_refresh_token_ends_the_whole_sign_in(
    anonymous_client: AsyncClient, user: Json
) -> None:
    first = await anonymous_client.post(
        "/auth/refresh", json={"refresh_token": user["refresh_token"]}
    )
    newest_token = first.json()["refresh_token"]

    replayed = await anonymous_client.post(
        "/auth/refresh", json={"refresh_token": user["refresh_token"]}
    )
    after_replay = await anonymous_client.post(
        "/auth/refresh", json={"refresh_token": newest_token}
    )

    assert replayed.status_code == status.HTTP_401_UNAUTHORIZED
    assert after_replay.status_code == status.HTTP_401_UNAUTHORIZED


async def test_unknown_refresh_token_is_rejected(anonymous_client: AsyncClient) -> None:
    response = await anonymous_client.post("/auth/refresh", json={"refresh_token": "A" * 43})

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.parametrize(
    "refresh_token",
    ["made-up", "A" * 42 + chr(0), chr(0xD800) * 43],
    ids=["too short", "NUL", "lone surrogate"],
)
async def test_a_refresh_token_no_sign_in_could_have_is_invalid_input(
    anonymous_client: AsyncClient, refresh_token: str
) -> None:
    """Refused for its shape, so that nothing tries to hash a lone surrogate, which cannot be
    encoded, and fail with a 500."""
    response = await anonymous_client.post(
        "/auth/refresh",
        # json.dumps escapes a lone surrogate, which httpx's own encoding cannot carry.
        content=json.dumps({"refresh_token": refresh_token}),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert [error["pointer"] for error in response.json()["errors"]] == ["#/refresh_token"]


async def test_log_out_ends_the_sign_in(anonymous_client: AsyncClient, user: Json) -> None:
    response = await anonymous_client.post(
        "/auth/logout", json={"refresh_token": user["refresh_token"]}
    )
    refreshed = await anonymous_client.post(
        "/auth/refresh", json={"refresh_token": user["refresh_token"]}
    )

    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert refreshed.status_code == status.HTTP_401_UNAUTHORIZED


async def test_logging_out_one_sign_in_keeps_the_others(
    anonymous_client: AsyncClient, user: Json
) -> None:
    second_sign_in = await anonymous_client.post(
        "/auth/login", json={"email": user["email"], "password": PASSWORD}
    )

    await anonymous_client.post("/auth/logout", json={"refresh_token": user["refresh_token"]})
    refreshed = await anonymous_client.post(
        "/auth/refresh", json={"refresh_token": second_sign_in.json()["refresh_token"]}
    )

    assert refreshed.status_code == status.HTTP_200_OK


async def test_the_purge_deletes_ended_sign_ins_and_keeps_live_ones_whole(
    app: FastAPI, anonymous_client: AsyncClient, user: Json
) -> None:
    credentials = {"email": user["email"], "password": PASSWORD}
    expired = (await anonymous_client.post("/auth/login", json=credentials)).json()
    logged_out = (await anonymous_client.post("/auth/login", json=credentials)).json()
    await anonymous_client.post("/auth/logout", json={"refresh_token": logged_out["refresh_token"]})
    used = user["refresh_token"]
    newest = (await anonymous_client.post("/auth/refresh", json={"refresh_token": used})).json()
    await _expire_refresh_tokens(app, expired["refresh_token"], used)

    async with app.state.sessions() as session:
        await auth.purge_ended_sign_ins(session)

    assert await _stored_token_hashes(app) == {
        hash_random_token(used),
        hash_random_token(newest["refresh_token"]),
    }
    # The used token still finds its sign-in, so sending it again still ends that sign-in.
    replayed = await anonymous_client.post("/auth/refresh", json={"refresh_token": used})
    after_replay = await anonymous_client.post(
        "/auth/refresh", json={"refresh_token": newest["refresh_token"]}
    )
    assert (replayed.status_code, after_replay.status_code) == (401, 401)


async def _expire_refresh_tokens(app: FastAPI, *tokens: str) -> None:
    async with app.state.sessions() as session, session.begin():
        await session.execute(
            update(RefreshTokenRecord)
            .where(RefreshTokenRecord.token_hash.in_(hash_random_token(token) for token in tokens))
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )


async def _stored_token_hashes(app: FastAPI) -> set[str]:
    async with app.state.sessions() as session:
        return set(await session.scalars(select(RefreshTokenRecord.token_hash)))


async def test_changing_the_password_ends_every_sign_in(
    anonymous_client: AsyncClient, user: Json
) -> None:
    """Whoever else knew the old password is signed out too. Access tokens already issued last
    out their 15 minutes (ADR-0008)."""
    credentials = {"email": user["email"], "password": PASSWORD}
    other_sign_in = (await anonymous_client.post("/auth/login", json=credentials)).json()

    changed = await anonymous_client.post(
        "/auth/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=user["headers"],
    )
    refreshed = [
        await anonymous_client.post("/auth/refresh", json={"refresh_token": token})
        for token in (user["refresh_token"], other_sign_in["refresh_token"])
    ]
    with_the_old = await anonymous_client.post("/auth/login", json=credentials)
    with_the_new = await anonymous_client.post(
        "/auth/login", json=credentials | {"password": NEW_PASSWORD}
    )
    still_signed_in = await anonymous_client.get("/users/me", headers=user["headers"])

    assert changed.status_code == status.HTTP_204_NO_CONTENT
    assert [response.status_code for response in refreshed] == [401, 401]
    assert (with_the_old.status_code, with_the_new.status_code) == (401, 200)
    assert still_signed_in.status_code == status.HTTP_200_OK


async def test_a_wrong_current_password_changes_nothing(
    anonymous_client: AsyncClient, user: Json
) -> None:
    refused = await anonymous_client.post(
        "/auth/password",
        json={"current_password": "not the password at all", "new_password": NEW_PASSWORD},
        headers=user["headers"],
    )
    refreshed = await anonymous_client.post(
        "/auth/refresh", json={"refresh_token": user["refresh_token"]}
    )
    logged_in = await anonymous_client.post(
        "/auth/login", json={"email": user["email"], "password": PASSWORD}
    )

    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert (refreshed.status_code, logged_in.status_code) == (200, 200)


async def test_a_new_password_must_meet_the_policy(
    anonymous_client: AsyncClient, user: Json
) -> None:
    response = await anonymous_client.post(
        "/auth/password",
        json={"current_password": PASSWORD, "new_password": "too short"},
        headers=user["headers"],
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert [error["pointer"] for error in response.json()["errors"]] == ["#/new_password"]


async def test_logging_out_everywhere_ends_every_sign_in_but_no_one_elses(
    anonymous_client: AsyncClient, user: Json, create_user: Factory
) -> None:
    other_sign_in = (
        await anonymous_client.post(
            "/auth/login", json={"email": user["email"], "password": PASSWORD}
        )
    ).json()
    someone_else = await create_user("bea@example.com")

    response = await anonymous_client.post("/auth/logout-all", headers=user["headers"])
    refreshed = [
        await anonymous_client.post("/auth/refresh", json={"refresh_token": token})
        for token in (
            user["refresh_token"],
            other_sign_in["refresh_token"],
            someone_else["refresh_token"],
        )
    ]

    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert [response.status_code for response in refreshed] == [401, 401, 200]


async def test_a_sign_in_ends_30_days_after_logging_in_however_often_it_is_refreshed(
    app: FastAPI, anonymous_client: AsyncClient
) -> None:
    """Every refresh token of a sign-in expires when its first did: refreshing never prolongs it,
    so a sign-in ends, and its used tokens stop piling up."""
    await anonymous_client.post(
        "/auth/register", json={"email": "ada@example.com", "password": PASSWORD}
    )
    before = datetime.now(UTC)
    first = (
        await anonymous_client.post(
            "/auth/login", json={"email": "ada@example.com", "password": PASSWORD}
        )
    ).json()["refresh_token"]
    after = datetime.now(UTC)
    second = (await anonymous_client.post("/auth/refresh", json={"refresh_token": first})).json()[
        "refresh_token"
    ]

    async with app.state.sessions() as session:
        expiries = {
            token: await session.scalar(
                select(RefreshTokenRecord.expires_at).where(
                    RefreshTokenRecord.token_hash == hash_random_token(token)
                )
            )
            for token in (first, second)
        }

    assert timedelta(days=30) == SIGN_IN_LIFETIME
    assert before + SIGN_IN_LIFETIME <= expiries[first] <= after + SIGN_IN_LIFETIME
    assert expiries[second] == expiries[first]


async def test_a_token_minted_while_its_sign_in_was_being_ended_is_refused(
    app: FastAPI, anonymous_client: AsyncClient, user: Json
) -> None:
    """A refresh that commits while a revocation runs inserts a token that the revoking UPDATE
    cannot see, though it revokes the token the refresh replaced. That left behind, the new token
    is refused all the same, since its sign-in has a revoked token."""
    replaced = user["refresh_token"]
    minted = (
        await anonymous_client.post("/auth/refresh", json={"refresh_token": replaced})
    ).json()["refresh_token"]
    async with app.state.sessions() as session, session.begin():
        await session.execute(
            update(RefreshTokenRecord)
            .where(RefreshTokenRecord.token_hash == hash_random_token(replaced))
            .values(revoked_at=datetime.now(UTC))
        )

    response = await anonymous_client.post("/auth/refresh", json={"refresh_token": minted})

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


async def test_a_login_checked_against_a_password_changed_meanwhile_fails(
    app: FastAPI,
    anonymous_client: AsyncClient,
    user: Json,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Checking takes a while, outside any transaction, and the password may change meanwhile:
    then the login fails, rather than start a sign-in that the change did not end."""

    async def verify_while_the_password_changes(password_hash: str | None, password: str) -> bool:
        verified = await verify_password(password_hash, password)
        async with app.state.sessions() as session, session.begin():
            await users.update_password_hash(session, UUID(user["id"]), "the change's hash")
        return verified

    monkeypatch.setattr(auth, "verify_password", verify_while_the_password_changes)

    response = await anonymous_client.post(
        "/auth/login", json={"email": user["email"], "password": PASSWORD}
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert (
        f"Login failed for user {user['id']}: the password hash changed as it was checked"
        in caplog.messages
    )


async def test_a_change_checked_against_a_password_changed_meanwhile_fails(
    app: FastAPI,
    anonymous_client: AsyncClient,
    user: Json,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The change that committed first stands, rather than be overwritten by one that checked the
    password it replaced."""

    async def verify_while_the_password_changes(password_hash: str | None, password: str) -> bool:
        verified = await verify_password(password_hash, password)
        async with app.state.sessions() as session, session.begin():
            await users.update_password_hash(session, UUID(user["id"]), "the first change's hash")
        return verified

    monkeypatch.setattr(auth, "verify_password", verify_while_the_password_changes)

    response = await anonymous_client.post(
        "/auth/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=user["headers"],
    )
    async with app.state.sessions() as session:
        stored = await users.password_hash_of(session, UUID(user["id"]))

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert stored == "the first change's hash"
    assert (
        f"Password change refused for user {user['id']}: the password hash changed as it was "
        "checked" in caplog.messages
    )
