"""The faults the suite injects into the running system: a broker link that can be cut, a payment
provider that fails as each test plans, points at which a worker dies, messages delivered more
than once, and messages published by a user other than the service their type names."""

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
    """A TCP proxy in front of RabbitMQ, through which every worker connects. Cutting it drops every
    connection and refuses new ones, as when the broker goes down, until it is restored. Copied from
    the messaging library's tests, since test suites do not import each other."""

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
        """Drop every connection, and refuse new ones until restored."""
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
            if self._cut:  # cut while this connection was being made, so never in its reach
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
            writer.close()  # So the transfer in the other direction ends too.


class Unavailable:
    """The provider refuses the call before it does anything, as one that is down would."""

    async def __call__[T](self, call: Callable[[], Awaitable[T]]) -> T:
        raise ProviderUnavailableError("The payment provider is unavailable.")


class LostAnswer:
    """The provider acts, but its answer never reaches the job that asked."""

    async def __call__[T](self, call: Callable[[], Awaitable[T]]) -> T:
        await call()
        raise ConnectionResetError("The payment provider's answer was lost.")


class Gate:
    """The call waits until the test opens the gate, so the test decides what happens meanwhile."""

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
    """Faults the simulated provider suffers, planned booking by booking: each call takes the next
    fault planned for its booking and operation, and a call with none left goes through."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._planned: defaultdict[tuple[str, UUID], deque[Fault]] = defaultdict(deque)
        charge, refund = Provider.charge, Provider.refund

        async def faulty_charge(
            provider: Provider, key: UUID, amount: int, currency: str, payment_method: str
        ) -> bool:
            return await self._suffer(
                "charge", key, lambda: charge(provider, key, amount, currency, payment_method)
            )

        async def faulty_refund(provider: Provider, key: UUID) -> None:
            await self._suffer("refund", key, lambda: refund(provider, key))

        monkeypatch.setattr(Provider, "charge", faulty_charge)
        monkeypatch.setattr(Provider, "refund", faulty_refund)

    def plan_charge(self, booking_id: str, *faults: Fault) -> None:
        self._planned["charge", UUID(booking_id)].extend(faults)

    def plan_refund(self, booking_id: str, *faults: Fault) -> None:
        self._planned["refund", UUID(booking_id)].extend(faults)

    async def _suffer[T](self, operation: str, key: UUID, call: Callable[[], Awaitable[T]]) -> T:
        planned = self._planned[operation, key]
        if not planned:
            return await call()
        return await planned.popleft()(call)


class DeathPoint:
    """Where a worker dies in a test: the first matching call to the function runs to its end, then
    never returns, so the test can kill the worker right there, as if its process had died at that
    moment. Every other call goes through."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        owner: object,
        name: str,
        matches: Callable[..., bool] = lambda *args: True,
    ) -> None:
        self.reached = asyncio.Event()
        original = getattr(owner, name)

        async def dying(*args: Any) -> Any:
            result = await original(*args)
            if not self.reached.is_set() and matches(*args):
                self.reached.set()
                await asyncio.Event().wait()  # the worker is killed while it waits here
            return result

        monkeypatch.setattr(owner, name, dying)


def publish_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every relay publish each message twice under its one id, as a relay does that dies
    after RabbitMQ took a message and before it deleted it from its outbox."""
    publish = outbox._publish

    async def twice(
        exchange: aio_pika.abc.AbstractExchange, record: OutboxRecord, sender: str | None
    ) -> None:
        await publish(exchange, record, sender)
        await publish(exchange, record, sender)

    monkeypatch.setattr(outbox, "_publish", twice)


class MessageTap:
    """Keeps a copy of every message the relays publish, for the test to deliver again later."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.published: list[Envelope] = []
        publish = outbox._publish

        async def tapped(
            exchange: aio_pika.abc.AbstractExchange, record: OutboxRecord, sender: str | None
        ) -> None:
            await publish(exchange, record, sender)
            self.published.append(outbox.envelope_of(record))

        monkeypatch.setattr(outbox, "_publish", tapped)


async def publish_as(
    rabbitmq_url: Callable[[str], str], sender: str, messages: Iterable[Envelope]
) -> None:
    """Publish each message straight to the exchange as `sender`, logged in as that user: RabbitMQ
    lets a message name no other as its sender. `rabbitmq_url` gives the broker's URL for a
    user."""
    async with await aio_pika.connect(rabbitmq_url(sender)) as connection:
        exchange = await outbox.get_exchange(await connection.channel())
        for message in messages:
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
    """Deliver each message again under a new id, as its sender would that sent it again long
    after the first, once the receiver's inbox had forgotten it."""
    for message in messages:
        copy = message.model_copy(update={"id": uuid4(), "time": datetime.now(UTC)})
        await publish_as(rabbitmq_url, sender_of(copy.type), [copy])
