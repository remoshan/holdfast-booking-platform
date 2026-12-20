"""Email verification: registering emails a link that verifies the address on opening, and a
member may book only once their address is verified. A link works for 48 hours, and only the
latest one sent; opening it again does no harm; and a user can ask for a new one until verified."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient, Response
from sqlalchemy import select, update

from holdfast.bookings.repositories.records import UserRecord
from holdfast.bookings.services import events
from holdfast.messaging.records import OutboxRecord

pytestmark = pytest.mark.anyio

type Json = dict[str, Any]
type Factory = Callable[..., Awaitable[Json]]
type VerificationLink = Callable[[str], Awaitable[str]]

EMAIL = "bea@example.com"
PASSWORD = "correct horse battery staple"


async def test_registering_emails_a_link_that_verifies_the_address_on_opening(
    app: FastAPI, anonymous_client: AsyncClient
) -> None:
    registered = (await _register(anonymous_client)).json()

    [requested] = await _verification_emails(app)
    opened = await anonymous_client.get(requested["link"])
    tokens = (
        await anonymous_client.post("/auth/login", json={"email": EMAIL, "password": PASSWORD})
    ).json()
    me = await anonymous_client.get(
        "/users/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )

    assert (requested["user_id"], requested["recipient"]) == (registered["id"], EMAIL)
    assert requested["link"].startswith("http://test/auth/verify-email?token=")
    expires_in = datetime.fromisoformat(requested["expires_at"]) - datetime.now(UTC)
    assert timedelta(hours=47) < expires_in <= timedelta(hours=48)
    assert opened.status_code == status.HTTP_200_OK
    assert opened.headers["Content-Type"].startswith("text/plain")
    assert opened.text == "Your email address is verified. You can close this page."
    assert me.json()["email_verified_at"] is not None


async def test_a_member_may_book_only_once_their_email_address_is_verified(
    anonymous_client: AsyncClient,
    create_user: Factory,
    create: Callable[[str, Json], Awaitable[Json]],
    organisation: Json,
    book: Callable[..., Awaitable[Response]],
    verification_link: VerificationLink,
) -> None:
    """Anyone can register with someone else's address, and each booking emails it."""
    bea = await create_user(EMAIL, verified=False)
    await create(f"/organisations/{organisation['id']}/members", {"email": EMAIL, "role": "member"})

    refused = await book("09:00", "10:00", headers=bea["headers"])
    await anonymous_client.get(await verification_link(EMAIL))
    booked = await book("09:00", "10:00", headers=bea["headers"])

    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert refused.json()["type"].endswith("#email-not-verified")
    assert booked.status_code == status.HTTP_201_CREATED


async def test_opening_the_link_again_does_no_harm_even_once_it_has_expired(
    app: FastAPI, anonymous_client: AsyncClient, verification_link: VerificationLink
) -> None:
    await _register(anonymous_client)
    link = await verification_link(EMAIL)
    first = await anonymous_client.get(link)
    verified_at = await _verified_at(app)
    await _expire_links(app)

    again = await anonymous_client.get(link)

    assert (first.status_code, again.status_code) == (status.HTTP_200_OK, status.HTTP_200_OK)
    assert await _verified_at(app) == verified_at


async def test_a_link_that_expired_before_it_was_opened_is_refused(
    app: FastAPI, anonymous_client: AsyncClient, verification_link: VerificationLink
) -> None:
    await _register(anonymous_client)
    link = await verification_link(EMAIL)
    await _expire_links(app)

    refused = await anonymous_client.get(link)

    assert refused.status_code == status.HTTP_401_UNAUTHORIZED
    assert "ask for a new one" in refused.json()["detail"]
    assert await _verified_at(app) is None


async def test_only_the_latest_link_works(
    anonymous_client: AsyncClient, create_user: Factory, verification_link: VerificationLink
) -> None:
    bea = await create_user(EMAIL, verified=False)
    first = await verification_link(EMAIL)

    asked = await anonymous_client.post("/auth/verification-email", headers=bea["headers"])
    latest = await verification_link(EMAIL)

    assert asked.status_code == status.HTTP_204_NO_CONTENT
    assert latest != first
    assert (await anonymous_client.get(first)).status_code == status.HTTP_401_UNAUTHORIZED
    assert (await anonymous_client.get(latest)).status_code == status.HTTP_200_OK


async def test_an_unknown_link_is_refused(anonymous_client: AsyncClient) -> None:
    refused = await anonymous_client.get("/auth/verify-email", params={"token": "made-up"})

    assert refused.status_code == status.HTTP_401_UNAUTHORIZED


async def test_a_verified_address_needs_no_new_link(
    app: FastAPI, anonymous_client: AsyncClient, user: Json
) -> None:
    before = len(await _verification_emails(app))

    refused = await anonymous_client.post("/auth/verification-email", headers=user["headers"])

    assert refused.status_code == status.HTTP_409_CONFLICT
    assert len(await _verification_emails(app)) == before


async def _register(client: AsyncClient) -> Response:
    registered = await client.post("/auth/register", json={"email": EMAIL, "password": PASSWORD})
    assert registered.status_code == status.HTTP_201_CREATED, registered.text
    return registered


async def _verification_emails(app: FastAPI) -> list[Json]:
    """What every verification email waiting in the outbox carries, the oldest first."""
    async with app.state.sessions() as session:
        return list(
            await session.scalars(
                select(OutboxRecord.data)
                .where(OutboxRecord.type == events.VERIFICATION_REQUESTED)
                .order_by(OutboxRecord.id)
            )
        )


async def _verified_at(app: FastAPI) -> datetime | None:
    async with app.state.sessions() as session:
        verified_at: datetime | None = await session.scalar(
            select(UserRecord.email_verified_at).where(UserRecord.email == EMAIL)
        )
        return verified_at


async def _expire_links(app: FastAPI) -> None:
    async with app.state.sessions() as session, session.begin():
        await session.execute(
            update(UserRecord).values(
                verification_token_expires_at=datetime.now(UTC) - timedelta(seconds=1)
            )
        )
