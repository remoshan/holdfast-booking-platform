"""Tests of workers that race over duplicates of the same command."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from holdfast.messaging.jobs import run_next_job
from holdfast.payments.handlers import build_handlers
from holdfast.payments.messages import (
    CHARGE_BOOKING,
    CHARGE_REFUNDED,
    CHARGE_SUCCEEDED,
    REFUND_BOOKING,
)
from holdfast.payments.provider import Provider
from holdfast.payments.records import ChargeStatus
from tests.support import (
    Ledger,
    ProviderCharges,
    Published,
    Receive,
    Sessions,
    StoredJobs,
    booking_reference,
    charge_command,
)

pytestmark = pytest.mark.anyio

RACING_WORKERS = 4
# Each copy has a new message id, so the inbox accepts all of them.
COPIES = 10
# Keeps the first worker's transaction open while the others start, so that the copies overlap.
FIRST_ANSWER_DELAY = timedelta(seconds=0.5)


async def test_racing_workers_charge_a_booking_once_despite_duplicate_commands(
    sessions: Sessions,
    provider: Provider,
    receive: Receive,
    ledger: Ledger,
    provider_charges: ProviderCharges,
    published: Published,
    stored_jobs: StoredJobs,
) -> None:
    booking_id = uuid4()
    now = datetime.now(UTC)
    for _ in range(COPIES):
        await receive(CHARGE_BOOKING, charge_command(booking_id), now)

    await _race(sessions, provider, now)

    assert [(charge.booking_id, charge.status) for charge in await ledger()] == [
        (booking_id, ChargeStatus.CHARGED)
    ]
    assert [provider_charge.idempotency_key for provider_charge in await provider_charges()] == [
        booking_id
    ]
    assert await published() == [(CHARGE_SUCCEEDED, booking_reference(booking_id))]
    assert await stored_jobs() == []


async def test_racing_workers_refund_a_booking_once_despite_duplicate_commands(
    sessions: Sessions,
    provider: Provider,
    receive: Receive,
    ledger: Ledger,
    provider_charges: ProviderCharges,
    published: Published,
    stored_jobs: StoredJobs,
) -> None:
    booking_id = uuid4()
    now = datetime.now(UTC)
    await receive(CHARGE_BOOKING, charge_command(booking_id), now)
    await run_next_job(sessions, build_handlers(provider), now)
    for _ in range(COPIES):
        await receive(REFUND_BOOKING, booking_reference(booking_id), now)

    await _race(sessions, provider, now)

    [charge] = await ledger()
    [provider_charge] = await provider_charges()
    assert charge.status is ChargeStatus.REFUNDED
    assert provider_charge.refunded_at is not None
    assert [message_type for message_type, _ in await published()] == [
        CHARGE_SUCCEEDED,
        CHARGE_REFUNDED,
    ]
    assert await stored_jobs() == []


async def _race(sessions: Sessions, provider: Provider, now: datetime) -> None:
    slow_to_answer = Provider(provider.sessions, delay=FIRST_ANSWER_DELAY)

    async def work() -> None:
        while await run_next_job(sessions, build_handlers(slow_to_answer), now):
            pass

    await asyncio.gather(*(work() for _ in range(RACING_WORKERS)))
