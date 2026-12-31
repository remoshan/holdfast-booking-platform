"""Test of a worker process killed between the provider's charge and the commit of its job.

This is the worst moment for a crash: the money has moved and the service has no record of it.
"""

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from holdfast.messaging.records import JobRecord
from holdfast.payments.messages import CHARGE_BOOKING, CHARGE_SUCCEEDED
from holdfast.payments.records import ChargeRecord, ChargeStatus
from tests.support import (
    Ledger,
    ProviderCharges,
    Published,
    Receive,
    Sessions,
    booking_reference,
    charge_command,
)

pytestmark = pytest.mark.anyio

WAIT_FOR_WORKER_SECONDS = 30


async def test_a_worker_killed_after_the_provider_charged_leaves_one_charge_and_one_reply(
    sessions: Sessions,
    database_url: str,
    receive: Receive,
    ledger: Ledger,
    provider_charges: ProviderCharges,
    published: Published,
) -> None:
    booking_id = uuid4()
    await receive(CHARGE_BOOKING, charge_command(booking_id), datetime.now(UTC))
    async with sessions() as holding:
        # This uncommitted ledger row blocks the worker's own insert of the same key, so the
        # worker waits after the provider has charged and before its job commits.
        holding.add(
            ChargeRecord(
                booking_id=booking_id, amount=1, currency="EUR", status=ChargeStatus.DECLINED
            )
        )
        await holding.flush()
        async with _worker(database_url) as worker:
            await _eventually(lambda: _a_query_waits_for_a_lock(sessions))
            charged_before_the_kill = len(await provider_charges())
            worker.kill()
            await worker.wait()
        await holding.rollback()

    async with _worker(database_url):
        await _eventually(lambda: _no_jobs_left(sessions))

    [charge] = await ledger()
    assert charged_before_the_kill == 1
    assert charge.status is ChargeStatus.CHARGED
    assert len(await provider_charges()) == 1
    # No broker listens at the configured address, so the reply stays in the outbox.
    assert await published() == [(CHARGE_SUCCEEDED, booking_reference(booking_id))]


@asynccontextmanager
async def _worker(database_url: str) -> AsyncIterator[asyncio.subprocess.Process]:
    """Run a worker in its own process, as in production, and kill it on exit if it still runs.

    Its log goes to the test's output.
    """
    settings = {
        "DATABASE_URL": database_url,
        # Nothing listens here: the job is already stored, so the worker does not need the broker.
        "RABBITMQ_URL": "amqp://payments:payments@127.0.0.1:1/",
        # Overrides failure settings exported by the developer's shell.
        "PROVIDER_DELAY_SECONDS": "0",
        "PROVIDER_FAILURE_RATE": "0",
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "holdfast.payments.worker", env=os.environ | settings
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def _a_query_waits_for_a_lock(sessions: Sessions) -> bool:
    async with sessions() as session:
        waiting = await session.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                " AND backend_type = 'client backend' AND wait_event_type = 'Lock'"
            )
        )
        return bool(waiting)


async def _no_jobs_left(sessions: Sessions) -> bool:
    async with sessions() as session:
        return (await session.scalars(select(JobRecord.id).limit(1))).first() is None


async def _eventually(condition: Callable[[], Awaitable[bool]]) -> None:
    """Wait until the condition holds, or raise TimeoutError after WAIT_FOR_WORKER_SECONDS."""
    async with asyncio.timeout(WAIT_FOR_WORKER_SECONDS):
        while True:
            if await condition():
                return
            await asyncio.sleep(0.1)
