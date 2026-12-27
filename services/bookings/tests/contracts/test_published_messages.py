"""The booking service's side of its contracts, as the provider of the messages that notifications
and payments receive. Each message is produced by the service's own code against a real database
and wrapped as the relay wraps it, then checked against every contract in pacts/ that names this
service as its provider."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from pact import Verifier
from pact._server import HandlerHttpServer
from pact.types import Message
from sqlalchemy import select

from holdfast.bookings.domain.reminders import REMINDER_LEAD
from holdfast.bookings.services import jobs
from holdfast.messaging import outbox
from holdfast.messaging.jobs import run_next_job
from holdfast.messaging.records import OutboxRecord

pytestmark = pytest.mark.anyio

type Json = dict[str, Any]
type Book = Callable[..., Awaitable[Response]]
type Pay = Callable[..., Awaitable[Response]]
type Settle = Callable[..., Awaitable[bool]]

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


async def test_the_service_sends_every_message_as_its_consumers_expect(
    app: FastAPI,
    client: AsyncClient,
    user: Json,
    book: Book,
    pay: Pay,
    settle: Settle,
    free_resource: Json,
) -> None:
    free = (await book("09:00", "10:00", resource_id=free_resource["id"])).json()
    cancelled = (await book("10:00", "11:00", resource_id=free_resource["id"])).json()
    await client.post(f"{_path(cancelled)}/cancel")
    paid = (await book("11:00", "12:00")).json()
    await pay(paid)
    await settle("charge_succeeded", paid)
    await client.post(f"{_path(paid)}/cancel")
    await settle("charge_refunded", paid)
    declined = (await book("12:00", "13:00")).json()
    await pay(declined, "pm_card_declined")
    await settle("charge_declined", declined)
    remind_at = datetime.fromisoformat(free["start"]) - REMINDER_LEAD
    while await run_next_job(app.state.sessions, jobs.HANDLERS, remind_at):
        pass
    sent = await _sent(app)
    # Pact serves each message to its verifier from a local server on IPv4. Naming that address
    # spares a failed try over IPv6 first, a third of a second per message on Windows.
    verifier = (
        Verifier("bookings", host="127.0.0.1")
        .add_source(PACTS)
        .message_handler(
            {
                "a booking confirmed event for a free booking": sent[
                    "bookings.booking_confirmed", free["id"]
                ],
                "a booking confirmed event for a paid booking": sent[
                    "bookings.booking_confirmed", paid["id"]
                ],
                "a booking cancelled event": sent["bookings.booking_cancelled", cancelled["id"]],
                "a reminder due event": sent["bookings.reminder_due", free["id"]],
                "a payment failed event": sent["bookings.payment_failed", declined["id"]],
                "a refund issued event": sent["bookings.refund_issued", paid["id"]],
                "a command to charge a booking": sent["bookings.charge_booking", paid["id"]],
                "a command to refund a booking": sent["bookings.refund_booking", paid["id"]],
                # Sent when `user` registered.
                "a verification requested event": sent[
                    "bookings.verification_requested", user["email"]
                ],
            }
        )
    )

    try:
        await asyncio.to_thread(verifier.verify)
    except RuntimeError:
        pytest.fail(verifier.output(strip_ansi=True))


def _path(booking: Json) -> str:
    return f"/organisations/{booking['organisation_id']}/bookings/{booking['id']}"


async def _sent(app: FastAPI) -> dict[tuple[str, str], Message]:
    """Every message waiting in the outbox, wrapped as the relay wraps it, by its type and the
    booking or email address it is about."""
    async with app.state.sessions() as session:
        rows = await session.scalars(select(OutboxRecord))
        return {
            (row.type, row.data.get("booking_id", row.data.get("recipient"))): {
                "contents": outbox.envelope_of(row).model_dump_json().encode(),
                "metadata": None,
                "content_type": "application/json",
            }
            for row in rows
        }
