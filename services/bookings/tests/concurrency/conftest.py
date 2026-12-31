"""Fixtures for the concurrency suite.

Races that must reach the database together use a different member for each request, because
one member's bookings are serialised by a lock.
"""

import sys
from dataclasses import replace
from datetime import UTC, datetime
from itertools import pairwise
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from sqlalchemy import update

from holdfast.bookings.api import rate_limits
from holdfast.bookings.core.security import issue_access_token
from holdfast.bookings.domain import bookings
from holdfast.bookings.domain.memberships import Role
from holdfast.bookings.repositories import memberships, users
from holdfast.bookings.repositories.records import UserRecord
from tests.support import AddMembers, Json


@pytest.fixture(autouse=True)
def unlimited_booking(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lift the rate limit and the cap on upcoming bookings, which the races would exceed."""
    monkeypatch.setattr(
        rate_limits, "BOOKING_PER_USER", replace(rate_limits.BOOKING_PER_USER, hits=sys.maxsize)
    )
    monkeypatch.setattr(bookings, "MAX_UPCOMING_BOOKINGS", sys.maxsize)


@pytest.fixture
def slots() -> list[tuple[str, str]]:
    """Forty back-to-back 15-minute slots that fill the opening hours, 08:00 to 18:00."""
    times = [f"{minutes // 60:02}:{minutes % 60:02}" for minutes in range(8 * 60, 18 * 60 + 1, 15)]
    return list(pairwise(times))


@pytest.fixture
def add_members(app: FastAPI, organisation: Json) -> AddMembers:
    """A function that creates members directly in the database and returns their sign-in headers.

    This bypasses the rate limits on registering and adding members.
    """

    async def add_members(count: int) -> list[dict[str, str]]:
        secret = app.state.settings.jwt_secret.get_secret_value()
        now = datetime.now(UTC)
        async with app.state.sessions() as session, session.begin():
            made = [
                await users.add(session, f"racer-{uuid4().hex}@example.com", "no password")
                for _ in range(count)
            ]
            # Booking requires a verified address, and these users are sent no link.
            await session.execute(
                update(UserRecord)
                .where(UserRecord.id.in_([user.id for user in made]))
                .values(email_verified_at=now)
            )
            for user in made:
                await memberships.add(session, UUID(organisation["id"]), user, Role.MEMBER)
        return [
            {"Authorization": f"Bearer {issue_access_token(user.id, secret, now)}"} for user in made
        ]

    return add_members
