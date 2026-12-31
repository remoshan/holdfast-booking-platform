import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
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
from tests.support import NEW_PASSWORD, PASSWORD, WRONG_PASSWORD, Factory, Json

pytestmark = pytest.mark.anyio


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
    ids=["an invalid email", "a password too short", "a password too long"],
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
    """The first login after a change of Argon2's settings replaces the stored hash.

    The second login proves that the new hash accepts the same password.
    """
    changed = PasswordHasher.from_parameters(replace(profiles.CHEAPEST, time_cost=2))
    monkeypatch.setattr(security, "_password_hasher", changed)
    credentials = {"email": user["email"], "password": PASSWORD}

    logins = [await anonymous_client.post("/auth/login", json=credentials) for _ in range(2)]

    async with app.state.sessions() as session:
        stored = await users.get_password_hash(session, UUID(user["id"]))
    assert [login.status_code for login in logins] == [200, 200]
    assert not changed.check_needs_rehash(stored)


@pytest.mark.parametrize(
    "credentials",
    [
        {"email": "ada@example.com", "password": "not the right password"},
        {"email": "nobody@example.com", "password": PASSWORD},
    ],
    ids=["a wrong password", "an unknown email"],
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
async def test_a_malformed_refresh_token_is_invalid_input(
    anonymous_client: AsyncClient, refresh_token: str
) -> None:
    """The format is checked first, because hashing a lone surrogate would fail with a 500."""
    response = await anonymous_client.post(
        "/auth/refresh",
        # json.dumps escapes a lone surrogate, which httpx's own JSON encoding rejects.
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


async def test_the_purge_deletes_ended_sign_ins_and_keeps_active_ones_whole(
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
    # The purge kept the used token, so sending it again ends the sign-in.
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
    """Access tokens that were already issued stay valid until they expire, up to 15 minutes."""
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
        json={"current_password": WRONG_PASSWORD, "new_password": NEW_PASSWORD},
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


async def test_logging_out_everywhere_ends_only_the_callers_sign_ins(
    anonymous_client: AsyncClient, user: Json, create_user: Factory
) -> None:
    other_sign_in = (
        await anonymous_client.post(
            "/auth/login", json={"email": user["email"], "password": PASSWORD}
        )
    ).json()
    other_user = await create_user("bea@example.com")

    response = await anonymous_client.post("/auth/logout-all", headers=user["headers"])
    refreshed = [
        await anonymous_client.post("/auth/refresh", json={"refresh_token": token})
        for token in (
            user["refresh_token"],
            other_sign_in["refresh_token"],
            other_user["refresh_token"],
        )
    ]

    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert [response.status_code for response in refreshed] == [401, 401, 200]


async def test_a_sign_in_ends_30_days_after_logging_in_however_often_it_is_refreshed(
    app: FastAPI, anonymous_client: AsyncClient, create_user: Factory
) -> None:
    """Every refresh token of a sign-in keeps the expiry time of the first one."""
    before = datetime.now(UTC)
    first = (await create_user())["refresh_token"]
    after = datetime.now(UTC)
    refreshed = await anonymous_client.post("/auth/refresh", json={"refresh_token": first})
    second = refreshed.json()["refresh_token"]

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


async def test_a_token_issued_while_its_sign_in_is_revoked_is_refused(
    app: FastAPI, anonymous_client: AsyncClient, user: Json
) -> None:
    """A refresh that commits during a revocation inserts a token the revoking UPDATE cannot see.

    The test sets up that result: the replaced token is revoked and the new one is not. The new
    one must be refused, because its family contains a revoked token.
    """
    replaced = user["refresh_token"]
    issued = (
        await anonymous_client.post("/auth/refresh", json={"refresh_token": replaced})
    ).json()["refresh_token"]
    async with app.state.sessions() as session, session.begin():
        await session.execute(
            update(RefreshTokenRecord)
            .where(RefreshTokenRecord.token_hash == hash_random_token(replaced))
            .values(revoked_at=datetime.now(UTC))
        )

    response = await anonymous_client.post("/auth/refresh", json={"refresh_token": issued})

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


async def test_a_login_fails_if_the_password_changes_while_it_is_checked(
    app: FastAPI,
    anonymous_client: AsyncClient,
    user: Json,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The password is checked outside a transaction, so it can change before the login commits.

    The login must then fail, or it would start a sign-in that the change did not end.
    """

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


async def test_a_password_change_fails_if_another_one_commits_first(
    app: FastAPI,
    anonymous_client: AsyncClient,
    user: Json,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The change that commits first wins, because the other one checked an outdated password."""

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
        stored = await users.get_password_hash(session, UUID(user["id"]))

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert stored == "the first change's hash"
    assert (
        f"Password change refused for user {user['id']}: the password hash changed as it was "
        "checked" in caplog.messages
    )
