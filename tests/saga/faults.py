"""The faults that the suite injects into the running system.

A test can cut the broker link, fail calls to the payment provider, stop a worker at a chosen
point, duplicate messages and publish a message as the wrong user.
"""

import asyncio
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, Self
from uuid import UUID, uuid4

import aio_pika
import pytest
from aio_pika import DeliveryMode, Message

from holdfast.messaging import outbox
from holdfast.messaging.envelope import Envelope, sender_of
from holdfast.messaging.records import OutboxRecord
from holdfast.payments.provider import Provider, ProviderUnavailableError


class FaultyLink:
    """A TCP proxy in front of RabbitMQ through which every worker connects.

    cut() acts like a broker that goes down. The class is a reduced copy of the one in
    libs/messaging/tests/support.py, because test suites do not import each other.
    """

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._cut = False
        self._writers: set[asyncio.StreamWriter] = set()

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self._server.close()
        self.cut()
        await self._server.wait_closed()

    @property
    def port(self) -> int:
        port: int = self._server.sockets[0].getsockname()[1]
        return port

    def cut(self) -> None:
        """Drop every connection, and close new ones immediately, until restore() is called."""
        self._cut = True
        for writer in self._writers:
            writer.close()

    def restore(self) -> None:
        self._cut = False

    async def _accept(
        self, client_reader: asyncio.StreamReader, client: asyncio.StreamWriter
    ) -> None:
        writers = [client]
        try:
            if self._cut:
                return
            server_reader, server = await asyncio.open_connection(*self._target)
            writers.append(server)
            # The link was cut while this connection was being opened, so cut() did not close it.
            if self._cut:
                return
            self._writers.update(writers)
            await asyncio.gather(
                self._carry(client_reader, server), self._carry(server_reader, client)
            )
        except OSError:
            pass
        finally:
            for writer in writers:
                self._writers.discard(writer)
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()

    async def _carry(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        finally:
            # Ends the transfer in the other direction as well.
            writer.close()


class Unavailable:
    """The provider refuses the call before it does anything."""

    async def __call__[T](self, call: Callable[[], Awaitable[T]]) -> T:
        raise ProviderUnavailableError("The payment provider is unavailable.")


class LostAnswer:
    """The provider acts, but its answer never reaches the job."""

    async def __call__[T](self, call: Callable[[], Awaitable[T]]) -> T:
        await call()
        raise ConnectionResetError("The payment provider's answer was lost.")


class Gate:
    """The call stays in flight until the test opens the gate, then reaches the provider."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self._opened = asyncio.Event()

    def open(self) -> None:
        self._opened.set()

    async def __call__[T](self, call: Callable[[], Awaitable[T]]) -> T:
        self.reached.set()
        await self._opened.wait()
        return await call()


type Fault = Unavailable | LostAnswer | Gate


class ProviderFaults:
    """Injects faults into the simulated provider's calls, planned per booking and operation.

    Each call consumes the next planned fault. A call without one runs as usual.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._planned: defaultdict[tuple[str, UUID], deque[Fault]] = defaultdict(deque)
        charge, refund = Provider.charge, Provider.refund

        async def faulty_charge(
            provider: Provider, key: UUID, amount: int, currency: str, payment_method: str
        ) -> bool:
            return await self._call_with_fault(
                "charge", key, lambda: charge(provider, key, amount, currency, payment_method)
            )

        async def faulty_refund(provider: Provider, key: UUID) -> None:
            await self._call_with_fault("refund", key, lambda: refund(provider, key))

        monkeypatch.setattr(Provider, "charge", faulty_charge)
        monkeypatch.setattr(Provider, "refund", faulty_refund)

    def plan_charge(self, booking_id: str, *faults: Fault) -> None:
        self._planned["charge", UUID(booking_id)].extend(faults)

    def plan_refund(self, booking_id: str, *faults: Fault) -> None:
        self._planned["refund", UUID(booking_id)].extend(faults)

    async def _call_with_fault[T](
        self, operation: str, key: UUID, call: Callable[[], Awaitable[T]]
    ) -> T:
        planned = self._planned[operation, key]
        if not planned:
            return await call()
        return await planned.popleft()(call)


class CrashPoint:
    """Stops a worker at a chosen point, so that a test can kill it there.

    The first matching call to the function runs to its end but never returns. System.crash()
    then cancels the worker as if its process had been killed at that moment. All other calls
    run as usual.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        owner: object,
        name: str,
        matches: Callable[..., bool] = lambda *args: True,
    ) -> None:
        self.reached = asyncio.Event()
        original = getattr(owner, name)

        async def stopping_after_match(*args: Any) -> Any:
            result = await original(*args)
            if not self.reached.is_set() and matches(*args):
                self.reached.set()
                await asyncio.Event().wait()  # The test kills the worker here.
            return result

        monkeypatch.setattr(owner, name, stopping_after_match)


def publish_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every relay publish each message twice under the same id.

    This happens when a relay stops after RabbitMQ accepts a message and before it deletes the row.
    """
    publish = outbox._publish

    async def twice(
        exchange: aio_pika.abc.AbstractExchange, record: OutboxRecord, sender: str | None
    ) -> None:
        await publish(exchange, record, sender)
        await publish(exchange, record, sender)

    monkeypatch.setattr(outbox, "_publish", twice)


class MessageTap:
    """Keeps a copy of every published message, so that a test can deliver it again."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.published: list[Envelope] = []
        publish = outbox._publish

        async def tapped(
            exchange: aio_pika.abc.AbstractExchange, record: OutboxRecord, sender: str | None
        ) -> None:
            await publish(exchange, record, sender)
            self.published.append(outbox.to_envelope(record))

        monkeypatch.setattr(outbox, "_publish", tapped)


async def publish_as(rabbitmq_url: Callable[[str], str], sender: str, message: Envelope) -> None:
    """Publish a message directly to the exchange, logged in as `sender`.

    RabbitMQ rejects a message that names any other user as its sender. `rabbitmq_url` returns
    the broker's URL for a user.
    """
    async with await aio_pika.connect(rabbitmq_url(sender)) as connection:
        exchange = await outbox.get_exchange(await connection.channel())
        await exchange.publish(
            Message(
                message.model_dump_json().encode(),
                message_id=str(message.id),
                type=message.type,
                content_type="application/json",
                delivery_mode=DeliveryMode.PERSISTENT,
                user_id=sender,
            ),
            routing_key=message.type,
        )


async def deliver_again(rabbitmq_url: Callable[[str], str], messages: Iterable[Envelope]) -> None:
    """Deliver each message again under a new id, which the inbox does not recognise.

    This simulates a duplicate that arrives after the inbox has deleted the first copy's id.
    """
    for message in messages:
        copy = message.model_copy(update={"id": uuid4(), "time": datetime.now(UTC)})
        await publish_as(rabbitmq_url, sender_of(copy.type), copy)
