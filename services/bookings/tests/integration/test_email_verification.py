"""Tests of email verification: the emailed link, and booking only with a verified address."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient
from sqlalchemy import select, update

from holdfast.bookings.repositories.records import UserRecord
from holdfast.bookings.services import events
from holdfast.messaging.records import OutboxRecord
from tests.support import Book, Create, Factory, Json, VerificationLink

pytestmark = pytest.mark.anyio

EMAIL = "bea@example.com"


async def test_registering_emails_a_link_that_verifies_the_address_on_opening(
    app: FastAPI, anonymous_client: AsyncClient, create_user: Factory
) -> None:
    bea = await create_user(EMAIL, verified=False)

    [requested] = await _verification_emails(app)
    opened = await anonymous_client.get(requested["link"])
    me = await anonymous_client.get("/users/me", headers=bea["headers"])

    assert requested["recipient"] == EMAIL
    assert requested["link"].startswith("http://test/auth/verify-email?token=")
    expires_in = datetime.fromisoformat(requested["expires_at"]) - datetime.now(UTC)
    assert timedelta(hours=47) < expires_in <= timedelta(hours=48)
    assert opened.status_code == status.HTTP_200_OK
    assert opened.headers["Content-Type"].startswith("text/plain")
    assert opened.text == "Your email address is verified. You can close this page."
    assert me.json()["email_verified_at"] is not None


async def test_a_member_may_book_only_after_verifying_their_email_address(
    anonymous_client: AsyncClient,
    create_user: Factory,
    create: Create,
    organisation: Json,
    book: Book,
    verification_link: VerificationLink,
) -> None:
    """Anyone can register an address they do not own, and each booking sends emails to it."""
    bea = await create_user(EMAIL, verified=False)
    await create(f"/organisations/{organisation['id']}/members", {"email": EMAIL, "role": "member"})

    refused = await book("09:00", "10:00", headers=bea["headers"])
    await anonymous_client.get(await verification_link(EMAIL))
    booked = await book("09:00", "10:00", headers=bea["headers"])

    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert refused.json()["type"].endswith("#email-not-verified")
    assert booked.status_code == status.HTTP_201_CREATED


async def test_opening_the_link_again_changes_nothing_even_after_it_expires(
    app: FastAPI,
    anonymous_client: AsyncClient,
    create_user: Factory,
    verification_link: VerificationLink,
) -> None:
    await create_user(EMAIL, verified=False)
    link = await verification_link(EMAIL)
    first = await anonymous_client.get(link)
    verified_at = await _verified_at(app)
    await _expire_links(app)

    again = await anonymous_client.get(link)

    assert (first.status_code, again.status_code) == (status.HTTP_200_OK, status.HTTP_200_OK)
    assert await _verified_at(app) == verified_at


async def test_a_link_that_expired_before_it_was_opened_is_refused(
    app: FastAPI,
    anonymous_client: AsyncClient,
    create_user: Factory,
    verification_link: VerificationLink,
) -> None:
    await create_user(EMAIL, verified=False)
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


async def _verification_emails(app: FastAPI) -> list[Json]:
    """Return the data of every verification email in the outbox, oldest first."""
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
