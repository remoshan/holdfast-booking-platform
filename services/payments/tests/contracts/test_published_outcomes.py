"""The payments service's side of its contracts, as the provider of the outcomes the booking
service receives. Each outcome is produced by the service's own handlers against a real database
and wrapped as the relay wraps it, then checked against every contract in pacts/ that names this
service as its provider."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pact import Verifier
from pact._server import HandlerHttpServer
from pact.types import Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from holdfast.messaging import outbox
from holdfast.messaging.jobs import run_next_job
from holdfast.messaging.records import OutboxRecord
from holdfast.payments.handlers import handlers
from holdfast.payments.messages import (
    CHARGE_BOOKING,
    CHARGE_DECLINED,
    CHARGE_REFUNDED,
    CHARGE_SUCCEEDED,
    REFUND_BOOKING,
)
from holdfast.payments.provider import Provider
from tests.support import Json, about_booking, charge_command

pytestmark = pytest.mark.anyio

type Sessions = async_sessionmaker[AsyncSession]
type Receive = Callable[[str, Json, datetime], Awaitable[None]]

PACTS = Path(__file__).parents[4] / "pacts"


@pytest.fixture(autouse=True)
def close_the_message_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    """pact-python 4.2 stops the server that relays each message to the verifier without closing
    its socket, which leaks the socket. Close it as the server stops."""
    stop = HandlerHttpServer.shutdown

    def stop_and_close(server: HandlerHttpServer[Any]) -> None:
        stop(server)
        server.server_close()

    monkeypatch.setattr(HandlerHttpServer, "shutdown", stop_and_close)


@pytest.fixture(autouse=True)
def do_not_track(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pact's verifier reports anonymous usage statistics unless told not to."""
    monkeypatch.setenv("PACT_DO_NOT_TRACK", "true")


async def test_the_service_sends_every_outcome_as_the_booking_service_expects(
    sessions: Sessions, provider: Provider, receive: Receive
) -> None:
    charged, declined = uuid4(), uuid4()
    now = datetime.now(UTC)
    await receive(CHARGE_BOOKING, charge_command(charged), now)
    await receive(CHARGE_BOOKING, charge_command(declined, "pm_card_declined"), now)
    await receive(REFUND_BOOKING, about_booking(charged), now + timedelta(seconds=1))
    while await run_next_job(sessions, handlers(provider), now + timedelta(seconds=1)):
        pass
    sent = await _sent(sessions)
    # Pact serves each message to its verifier from a local server on IPv4. Naming that address
    # spares a failed try over IPv6 first, a third of a second per message on Windows.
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
    """Every outcome waiting in the outbox, wrapped as the relay wraps it, by its type and the
    booking it settles."""
    async with sessions() as session:
        rows = await session.scalars(select(OutboxRecord))
        return {
            (row.type, row.data["booking_id"]): {
                "contents": outbox.envelope_of(row).model_dump_json().encode(),
                "metadata": None,
                "content_type": "application/json",
            }
            for row in rows
        }
