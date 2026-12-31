"""Helpers of the payments tests: types, commands and replies."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from holdfast.messaging.records import JobRecord
from holdfast.payments.records import ChargeRecord, ProviderChargeRecord

type Json = dict[str, Any]
type Sessions = async_sessionmaker[AsyncSession]
type BrokerUrl = Callable[[str], str]
type Receive = Callable[[str, Json, datetime], Awaitable[None]]
type StoredJobs = Callable[[], Awaitable[list[JobRecord]]]
type Published = Callable[[], Awaitable[list[tuple[str, Json]]]]
type Ledger = Callable[[], Awaitable[list[ChargeRecord]]]
type ProviderCharges = Callable[[], Awaitable[list[ProviderChargeRecord]]]

# The organisation of every test booking. The payments service only returns it in its replies.
ORGANISATION_ID = uuid4()


def charge_command(booking_id: UUID, payment_method: str = "pm_card_ok") -> Json:
    """Return the data of a command that charges the given card 20.00 EUR for the booking."""
    return booking_reference(booking_id) | {
        "amount": 2000,
        "currency": "EUR",
        "payment_method": payment_method,
    }


def booking_reference(booking_id: UUID) -> Json:
    """Return the two ids that make up a refund command and every reply."""
    return {"organisation_id": str(ORGANISATION_ID), "booking_id": str(booking_id)}
