"""The concurrency suite sends 50 retries of one booking as one member at the same moment, more
than the booking rate limit lets through, and books 40 slots as one member, more than the cap on
upcoming bookings allows, so here neither stops them. Races that must reach the database together
come from members of their own, whose bookings do not take turns on one member's lock."""

import sys
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any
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

type Json = dict[str, Any]


@pytest.fixture(autouse=True)
def unlimited_booking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        rate_limits, "BOOKING_PER_USER", replace(rate_limits.BOOKING_PER_USER, hits=sys.maxsize)
    )
    monkeypatch.setattr(bookings, "MAX_UPCOMING_BOOKINGS", sys.maxsize)


@pytest.fixture
def slots() -> list[tuple[str, str]]:
    """Forty back-to-back 15-minute slots, which fill the 08:00 to 18:00 opening hours exactly."""
    times = [f"{minutes // 60:02}:{minutes % 60:02}" for minutes in range(8 * 60, 18 * 60 + 1, 15)]
    return list(pairwise(times))


@pytest.fixture
def members(app: FastAPI, organisation: Json) -> Callable[[int], Awaitable[list[dict[str, str]]]]:
    """Make plain members of the organisation straight in the database, each with the header that
    signs them in: as many as a race needs, past the limits on registering and adding members."""

    async def members(count: int) -> list[dict[str, str]]:
        secret = app.state.settings.jwt_secret.get_secret_value()
        now = datetime.now(UTC)
        async with app.state.sessions() as session, session.begin():
            made = [
                await users.add(session, f"racer-{uuid4().hex}@example.com", "no password")
                for _ in range(count)
            ]
            # Verified at once: no one could open a link sent to these addresses.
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

    return members
