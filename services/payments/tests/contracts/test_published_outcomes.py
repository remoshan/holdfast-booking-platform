"""The payments service's side of its contracts, as the provider of the payment outcomes.

The service's own handlers produce each outcome against a real database. The test checks the
outcomes against every contract in pacts/ that names this service as its provider.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pact import Verifier
from pact._server import HandlerHttpServer
from pact.types import Message
from sqlalchemy import select

from holdfast.messaging import outbox
from holdfast.messaging.jobs import run_next_job
from holdfast.messaging.records import OutboxRecord
from holdfast.payments.handlers import build_handlers
from holdfast.payments.messages import (
    CHARGE_BOOKING,
    CHARGE_DECLINED,
    CHARGE_REFUNDED,
    CHARGE_SUCCEEDED,
    REFUND_BOOKING,
)
from holdfast.payments.provider import Provider
from tests.support import Receive, Sessions, booking_reference, charge_command

pytestmark = pytest.mark.anyio

PACTS = Path(__file__).parents[4] / "pacts"


@pytest.fixture(autouse=True)
def close_the_message_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Close the socket of pact-python's message relay, which its shutdown leaves open."""
    stop = HandlerHttpServer.shutdown

    def stop_and_close(server: HandlerHttpServer[Any]) -> None:
        stop(server)
        server.server_close()

    monkeypatch.setattr(HandlerHttpServer, "shutdown", stop_and_close)


@pytest.fixture(autouse=True)
def do_not_track(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the usage statistics that Pact's verifier reports by default."""
    monkeypatch.setenv("PACT_DO_NOT_TRACK", "true")


async def test_the_service_sends_every_outcome_as_the_booking_service_expects(
    sessions: Sessions, provider: Provider, receive: Receive
) -> None:
    charged, declined = uuid4(), uuid4()
    now = datetime.now(UTC)
    await receive(CHARGE_BOOKING, charge_command(charged), now)
    await receive(CHARGE_BOOKING, charge_command(declined, "pm_card_declined"), now)
    await receive(REFUND_BOOKING, booking_reference(charged), now + timedelta(seconds=1))
    while await run_next_job(sessions, build_handlers(provider), now + timedelta(seconds=1)):
        pass
    sent = await _sent(sessions)
    # Pact serves the messages to its verifier from a local server on IPv4. Naming that address
    # avoids a failed IPv6 attempt, which costs a third of a second per message on Windows.
    verifier = (
        Verifier("payments", host="127.0.0.1")
        .add_source(PACTS)
        .message_handler(
            {
                "an outcome saying a charge succeeded": sent[CHARGE_SUCCEEDED, str(charged)],
                "an outcome saying a charge was declined": sent[CHARGE_DECLINED, str(declined)],
                "an outcome saying a charge was refunded": sent[CHARGE_REFUNDED, str(charged)],
            }
        )
    )

    try:
        await asyncio.to_thread(verifier.verify)
    except RuntimeError:
        pytest.fail(verifier.output(strip_ansi=True))


async def _sent(sessions: Sessions) -> dict[tuple[str, str], Message]:
    """Return the enveloped outbox messages, keyed by type and booking id."""
    async with sessions() as session:
        rows = await session.scalars(select(OutboxRecord))
        return {
            (row.type, row.data["booking_id"]): {
                "contents": outbox.to_envelope(row).model_dump_json().encode(),
                "metadata": None,
                "content_type": "application/json",
            }
            for row in rows
        }
