"""Helpers of the notifications tests: types and the data of a booking event."""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from holdfast.messaging.records import JobRecord

type Json = dict[str, Any]
type Sessions = async_sessionmaker[AsyncSession]
type BrokerUrl = Callable[[str], str]
type SentEmails = Callable[[], Awaitable[list[Json]]]
type StoredJobs = Callable[[], Awaitable[list[JobRecord]]]


def booking_data(start: datetime) -> Json:
    """Return the data common to all booking events, for a booking that starts at `start`."""
    return {
        "booking_id": str(uuid4()),
        "recipient": "ada@example.com",
        "resource_name": "Room 1",
        "location_name": "Central",
        "address": "Damrak 1, Amsterdam",
        "timezone": "Europe/Amsterdam",
        "start": start.isoformat(),
        "end": (start + timedelta(hours=1)).isoformat(),
    }
