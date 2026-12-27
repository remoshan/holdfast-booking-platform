"""The system under test: the booking service's API and a worker of each service, run together in
this process against real Postgres, RabbitMQ, Redis and Mailpit; a booker who drives it through
the API; and what each service ends up holding, read straight from its database and from the mail
catcher."""

import asyncio
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum, auto
from itertools import count
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aio_pika
from aio_pika.abc import AbstractConnection
from httpx import ASGITransport, AsyncClient, Response
from redis.asyncio import Redis
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from faults import FaultyLink
from holdfast.bookings import worker as bookings_worker
from holdfast.bookings.core.config import ApiSettings
from holdfast.bookings.core.config import WorkerSettings as BookingsSettings
from holdfast.bookings.main import create_app
from holdfast.bookings.repositories.records import Base as BookingsBase
from holdfast.bookings.repositories.records import BookingRecord
from holdfast.messaging.records import JobRecord, JobStatus, OutboxRecord
from holdfast.notifications import worker as notifications_worker
from holdfast.notifications.config import WorkerSettings as NotificationsSettings
from holdfast.notifications.records import Base as NotificationsBase
from holdfast.payments import worker as payments_worker
from holdfast.payments.config import WorkerSettings as PaymentsSettings
from holdfast.payments.records import Base as PaymentsBase
from holdfast.payments.records import ChargeRecord, ProviderChargeRecord

type Json = dict[str, Any]

WAIT_SECONDS = 30
"""How long a test waits for something the system should soon do."""
STOP_SECONDS = 5
"""How long the workers get to finish what they hold once told to stop, before they are killed."""
CHECK_INTERVAL = 0.1
QUIET_CHECKS = 3
"""How many checks in a row must find nothing to do before the system counts as settled."""
SOON = timedelta(seconds=2)
"""A job due within this long is work in hand: a retry, or the expiry of a short hold. One due
later, such as a reminder a day before a booking, is not."""
REPLAY = text("UPDATE jobs SET status = 'queued', attempts = 0, run_at = now() WHERE id = :id")
"""The statement the README gives operators for running a dead job again."""
JWT_SECRET = "a-secret-used-only-by-the-saga-suite"
PASSWORD = "correct horse battery staple"
VERIFICATION_EMAIL = "email_verification"
"""The kind of email, read from its Message-ID, that carries the link verifying an address."""
MAIL_FROM = "Holdfast <bookings@example.com>"
TIMEZONE = "Europe/Amsterdam"
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
OPENING_HOUR, CLOSING_HOUR = 8, 18
FIRST_DAY_AHEAD = 7
"""How many days ahead the booker's first booking is: inside the horizon, and never in the past."""


class Service(StrEnum):
    BOOKINGS = auto()
    PAYMENTS = auto()
    NOTIFICATIONS = auto()


QUEUES = {
    Service.BOOKINGS: bookings_worker.QUEUE,
    Service.PAYMENTS: payments_worker.QUEUE,
    Service.NOTIFICATIONS: notifications_worker.QUEUE,
}
RECORDS = {
    Service.BOOKINGS: BookingsBase,
    Service.PAYMENTS: PaymentsBase,
    Service.NOTIFICATIONS: NotificationsBase,
}
"""What each service keeps in its database."""
PUBLISHERS = (Service.BOOKINGS, Service.PAYMENTS)
"""The services that send messages, and so keep an outbox."""
RABBITMQ_CONFIG = Path(__file__).parents[2] / "deploy" / "rabbitmq"
"""Compose's broker definitions and settings: the exchange, each service's queue and its
bindings, the users, and the caps on every client, which the suite's broker loads too."""
BROKER_DEFINITIONS = "/etc/rabbitmq/definitions.json"
"""Where the definitions are inside the broker's container, which imports them as it starts."""
ADMINISTRATOR = "holdfast"
"""The broker's administrator, as whom the suite watches and empties the queues. Each service logs
in as a user named after it."""


@dataclass(frozen=True, slots=True)
class Infrastructure:
    """Where the services' databases, the broker, the mail catcher and the API's Redis listen."""

    database_urls: Mapping[Service, str]
    rabbitmq_host: str
    rabbitmq_port: int
    smtp_host: str
    smtp_port: int
    mail_api_url: str
    redis_url: str

    def rabbitmq_url(self, user: str) -> str:
        """The broker's URL for one of Compose's users, whose password is its name."""
        return f"amqp://{user}:{user}@{self.rabbitmq_host}:{self.rabbitmq_port}/"


@dataclass(frozen=True, slots=True)
class BookingState:
    status: str
    payment_status: str | None
    price: int
    hold_expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class Charge:
    """A booking's charge as the payments service's ledger records it."""

    status: str
    amount: int


@dataclass(frozen=True, slots=True)
class ProviderCharge:
    """A booking's charge as the provider's own books record it."""

    succeeded: bool
    refunded: bool
    amount: int


class Booker:
    """A member who owns an organisation with one meeting room, and books its hours one after
    another, a week or more ahead, pays for them and cancels them through the API."""

    def __init__(
        self, api: AsyncClient, headers: dict[str, str], organisation_id: str, resource_id: str
    ) -> None:
        self._api = api
        self._headers = headers
        self._organisation = f"/organisations/{organisation_id}"
        self._bookings = f"{self._organisation}/resources/{resource_id}/bookings"
        self._hours = count()

    async def book(self, headers: dict[str, str] | None = None) -> Json:
        """Book the room's next free hour, for 20.00 EUR, sending any other headers given."""
        hour = next(self._hours)
        hours_a_day = CLOSING_HOUR - OPENING_HOUR
        day = datetime.now(ZoneInfo(TIMEZONE)).date() + timedelta(
            days=FIRST_DAY_AHEAD + hour // hours_a_day
        )
        start = datetime.combine(day, time(OPENING_HOUR + hour % hours_a_day), ZoneInfo(TIMEZONE))
        response = await self._post(
            self._bookings,
            {"start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat()},
            headers,
        )
        assert response.status_code == 201, response.text
        booking: Json = response.json()
        return booking

    async def book_again(self, booking: Json) -> Response:
        """Ask for the hour of an earlier booking again."""
        return await self._post(self._bookings, {"start": booking["start"], "end": booking["end"]})

    async def pay(self, booking: Json, card: str = "pm_card_ok") -> None:
        response = await self.ask_to_pay(booking, card)
        assert response.status_code == 202, response.text

    async def ask_to_pay(self, booking: Json, card: str = "pm_card_ok") -> Response:
        return await self._post(f"{self._path(booking)}/pay", {"payment_method": card})

    async def cancel(self, booking: Json) -> None:
        response = await self.ask_to_cancel(booking)
        assert response.status_code == 200, response.text

    async def ask_to_cancel(self, booking: Json) -> Response:
        return await self._post(f"{self._path(booking)}/cancel")

    def _path(self, booking: Json) -> str:
        return f"{self._organisation}/bookings/{booking['id']}"

    async def _post(
        self, path: str, body: Json | None = None, headers: dict[str, str] | None = None
    ) -> Response:
        return await self._api.post(path, json=body, headers={**self._headers, **(headers or {})})


class System:
    """The running services. A test drives them through a booker and the faults it injects, waits
    until they settle, and reads what each service ended up holding."""

    def __init__(
        self,
        infrastructure: Infrastructure,
        broker: FaultyLink,
        api: AsyncClient,
        mail: AsyncClient,
        rabbitmq: AbstractConnection,
    ) -> None:
        self.infrastructure = infrastructure
        self.broker = broker
        """The link every worker reaches RabbitMQ through, which the test can cut."""
        self._api = api
        self._mail = mail
        self._rabbitmq = rabbitmq
        self._engines = {
            service: create_async_engine(url)
            for service, url in infrastructure.database_urls.items()
        }
        self._stopping = asyncio.Event()
        self._workers: defaultdict[Service, list[asyncio.Task[None]]] = defaultdict(list)
        self.crashed: set[Service] = set()
        """The services whose workers the test killed."""

    def start(self, service: Service) -> None:
        """Start one more worker of the service."""
        self._workers[service].append(asyncio.create_task(self._run(service)))

    async def crash(self, service: Service) -> int:
        """Kill every worker of the service wherever it is, as if its process died: the work each
        held rolls back with no attempt recorded, and a delivery it had not acknowledged goes back
        to its queue. Return how many were killed, so that as many can be started again."""
        self.crashed.add(service)
        workers = self._workers.pop(service, [])
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        return len(workers)

    async def sign_up_booker(self) -> Booker:
        """Sign up a member who opens the link in their verification email, and owns an
        organisation, priced in EUR, with a meeting room at 20.00 an hour, open from 08:00 to
        18:00 every day."""
        credentials = {"email": "ada@example.com", "password": PASSWORD}
        registered = await self._api.post("/auth/register", json=credentials)
        assert registered.status_code == 201, registered.text
        verified = await self._api.get(await self._verification_link(credentials["email"]))
        assert verified.status_code == 200, verified.text
        tokens = (await self._api.post("/auth/login", json=credentials)).json()
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        organisation = await self._create(
            "/organisations", {"name": "Acme Cowork", "slug": "acme", "currency": "EUR"}, headers
        )
        location = await self._create(
            f"/organisations/{organisation['id']}/locations",
            {
                "name": "Central",
                "address": "Damrak 1, Amsterdam",
                "timezone": TIMEZONE,
                "opening_hours": {
                    day: {
                        "opens_at": f"{OPENING_HOUR:02}:00",
                        "closes_at": f"{CLOSING_HOUR:02}:00",
                    }
                    for day in WEEKDAYS
                },
            },
            headers,
        )
        room = await self._create(
            f"/organisations/{organisation['id']}/locations/{location['id']}/resources",
            {"name": "Room 1", "kind": "meeting_room", "capacity": 6, "hourly_price": 2000},
            headers,
        )
        return Booker(self._api, headers, organisation["id"], room["id"])

    async def check_health(self) -> None:
        """Ask the API for its health, as a proxy in front of it does all the time."""
        response = await self._api.get("/health")
        assert response.status_code == 200, response.text

    async def replay_dead_jobs(self, service: Service) -> None:
        """Run each of the service's dead jobs again, with the README's statement."""
        async with self._engines[service].begin() as connection:
            dead = await connection.scalars(
                select(JobRecord.id).where(JobRecord.status == JobStatus.DEAD)
            )
            for job_id in dead.all():
                await connection.execute(REPLAY, {"id": job_id})

    async def settle(self) -> None:
        """Wait until the system has nothing left to do, and goes on having nothing to do."""
        quiet = 0
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                while quiet < QUIET_CHECKS:
                    quiet = 0 if await self.work_in_hand() else quiet + 1
                    await asyncio.sleep(CHECK_INTERVAL)
        except TimeoutError:
            raise AssertionError(f"The system never settled: {await self.work_in_hand()}") from None

    async def until(self, booking: Json, status: str, payment_status: str | None) -> None:
        """Wait until the booking stands as given, such as expired while still charging."""
        expected = (status, payment_status)

        async def stands() -> bool:
            return await self.state(booking) == expected

        await self.eventually(stands, f"the booking to become {status}/{payment_status}")

    async def eventually(self, condition: Callable[[], Awaitable[bool]], what: str) -> None:
        """Wait for something the system should soon make true."""
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                while True:
                    if await condition():
                        return
                    await asyncio.sleep(CHECK_INTERVAL)
        except TimeoutError:
            raise AssertionError(f"Waited in vain for {what}") from None

    async def wait_for(self, event: asyncio.Event) -> None:
        """Wait until the system reaches a point the test marked, such as a gate."""
        async with asyncio.timeout(WAIT_SECONDS):
            await event.wait()

    async def state(self, booking: Json) -> tuple[str, str | None]:
        """Where the booking stands: its status and its payment's."""
        state = (await self.bookings())[booking["id"]]
        return state.status, state.payment_status

    async def emails(self, booking: Json) -> list[str]:
        """The kinds of email the booker got about the booking, such as confirmed, sorted."""
        return sorted(kind for kind, about in await self.sent_emails() if about == booking["id"])

    async def work_in_hand(self) -> list[str]:
        """What the system still has to do: messages waiting in an outbox or a queue, and jobs due
        soon, one a worker is running included. Empty once it has settled. Jobs fall due by this
        process's clock, as the workers' job loops judge them, not the database's."""
        work = []
        soon = datetime.now(UTC) + SOON
        for service, engine in self._engines.items():
            async with engine.connect() as connection:
                if service in PUBLISHERS:
                    waiting = await connection.scalar(
                        select(func.count()).select_from(OutboxRecord)
                    )
                    if waiting:
                        work.append(f"{waiting} messages in the {service} outbox")
                due = await connection.scalars(
                    select(JobRecord.kind).where(
                        JobRecord.status == JobStatus.QUEUED, JobRecord.run_at <= soon
                    )
                )
                work.extend(f"a {service} job, {kind}" for kind in due)
            if queued := await self._queued_messages(QUEUES[service]):
                work.append(f"{queued} messages in the {service} queue")
        return work

    async def bookings(self) -> dict[str, BookingState]:
        async with self._engines[Service.BOOKINGS].connect() as connection:
            rows = await connection.execute(
                select(
                    BookingRecord.id,
                    BookingRecord.status,
                    BookingRecord.payment_status,
                    BookingRecord.price,
                    BookingRecord.hold_expires_at,
                )
            )
            return {
                str(row.id): BookingState(
                    str(row.status),
                    None if row.payment_status is None else str(row.payment_status),
                    row.price,
                    row.hold_expires_at,
                )
                for row in rows
            }

    async def ledger(self) -> dict[str, Charge]:
        async with self._engines[Service.PAYMENTS].connect() as connection:
            rows = await connection.execute(
                select(ChargeRecord.booking_id, ChargeRecord.status, ChargeRecord.amount)
            )
            return {str(row.booking_id): Charge(str(row.status), row.amount) for row in rows}

    async def provider_books(self) -> dict[str, ProviderCharge]:
        async with self._engines[Service.PAYMENTS].connect() as connection:
            rows = await connection.execute(
                select(
                    ProviderChargeRecord.idempotency_key,
                    ProviderChargeRecord.succeeded,
                    ProviderChargeRecord.refunded_at,
                    ProviderChargeRecord.amount,
                )
            )
            return {
                str(row.idempotency_key): ProviderCharge(
                    row.succeeded, row.refunded_at is not None, row.amount
                )
                for row in rows
            }

    async def failed_jobs(self, service: Service) -> list[tuple[str, str]]:
        """The service's jobs that have failed, each as its kind and its status: dead, or queued
        to be tried again."""
        async with self._engines[service].connect() as connection:
            rows = await connection.execute(
                select(JobRecord.kind, JobRecord.status).where(
                    or_(JobRecord.attempts > 0, JobRecord.status == JobStatus.DEAD)
                )
            )
            return [(row.kind, str(row.status)) for row in rows]

    async def outbox(self, service: Service) -> list[str]:
        """The types of the messages waiting in the service's outbox."""
        async with self._engines[service].connect() as connection:
            return list(await connection.scalars(select(OutboxRecord.type)))

    async def sent_emails(self) -> list[tuple[str, str]]:
        """Every email sent about a booking, as its kind, such as confirmed, and the id of the
        booking, both read from its Message-ID. The booker's verification email is left out."""
        sent = []
        for email in await self._emails():
            kind, _, rest = email["MessageID"].partition(".")
            if kind != VERIFICATION_EMAIL:
                sent.append((kind, rest.removesuffix("@holdfast")))
        return sent

    async def _emails(self) -> list[Json]:
        response = await self._mail.get("/api/v1/messages", params={"limit": 1000})
        emails: list[Json] = response.raise_for_status().json()["messages"]
        return emails

    async def _verification_link(self, recipient: str) -> str:
        """The link in the verification email sent to the recipient, once it arrives: the booking
        service's worker publishes it, and the notifications service's sends it."""
        async with asyncio.timeout(WAIT_SECONDS):
            while True:
                for email in await self._emails():
                    kind = email["MessageID"].partition(".")[0]
                    to = [address["Address"] for address in email["To"]]
                    if kind == VERIFICATION_EMAIL and to == [recipient]:
                        message = await self._mail.get(f"/api/v1/message/{email['ID']}")
                        body: str = message.raise_for_status().json()["Text"]
                        [link] = re.findall(r"https?://\S+", body)
                        return str(link)
                await asyncio.sleep(CHECK_INTERVAL)

    async def shut_down(self) -> None:
        """Stop every worker as a signal would, kill any still busy after a moment, then empty
        every database, every queue, the mail catcher and the API's rate limits for the next test.
        A worker that failed is reported once the next test has a clean start."""
        self._stopping.set()
        workers = [worker for workers in self._workers.values() for worker in workers]
        outcomes: list[BaseException | None] = []
        if workers:
            _, busy = await asyncio.wait(workers, timeout=STOP_SECONDS)
            for worker in busy:
                worker.cancel()
            outcomes = await asyncio.gather(*workers, return_exceptions=True)
        for service, engine in self._engines.items():
            async with engine.begin() as connection:
                # Rows that refer to another table's go first: the service's role may delete them,
                # but not truncate a table.
                for table in reversed(RECORDS[service].metadata.sorted_tables):
                    await connection.execute(delete(table))
            await engine.dispose()
        channel = await self._rabbitmq.channel()
        for queue in QUEUES.values():
            await (await channel.get_queue(queue)).purge()
        await channel.close()
        (await self._mail.delete("/api/v1/messages")).raise_for_status()
        async with Redis.from_url(self.infrastructure.redis_url) as redis:
            await redis.flushdb()
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                raise outcome

    async def _run(self, service: Service) -> None:
        url = self.infrastructure.database_urls[service]
        # As the service's own user, through the link a test can cut.
        broker = f"amqp://{service}:{service}@127.0.0.1:{self.broker.port}/"
        match service:
            case Service.BOOKINGS:
                settings = BookingsSettings(database_url=url, rabbitmq_url=broker)
                await bookings_worker.run_worker(settings, self._stopping)
            case Service.PAYMENTS:
                # The provider's trouble is pinned off, whatever the shell exports for trying
                # failures out.
                await payments_worker.run_worker(
                    PaymentsSettings(
                        database_url=url,
                        rabbitmq_url=broker,
                        provider_delay_seconds=0,
                        provider_failure_rate=0,
                    ),
                    self._stopping,
                )
            case Service.NOTIFICATIONS:
                await notifications_worker.run_worker(
                    NotificationsSettings(
                        database_url=url,
                        rabbitmq_url=broker,
                        smtp_host=self.infrastructure.smtp_host,
                        smtp_port=self.infrastructure.smtp_port,
                        mail_from=MAIL_FROM,
                    ),
                    self._stopping,
                )

    async def _create(self, path: str, body: Json, headers: dict[str, str]) -> Json:
        response = await self._api.post(path, json=body, headers=headers)
        assert response.status_code == 201, response.text
        created: Json = response.json()
        return created

    async def _queued_messages(self, queue: str) -> int:
        """How many messages wait in the queue, delivered to no consumer yet."""
        channel = await self._rabbitmq.channel()
        try:
            declared = await channel.declare_queue(queue, passive=True)
        finally:
            await channel.close()
        return declared.declaration_result.message_count or 0


@asynccontextmanager
async def running(infrastructure: Infrastructure) -> AsyncIterator[System]:
    """Run the booking service's API, and a worker of each service connected through a link to the
    broker that a test can cut, for the length of the block. Then stop them, and empty everything
    for the next test."""
    app = create_app(
        ApiSettings(
            database_url=infrastructure.database_urls[Service.BOOKINGS],
            jwt_secret=JWT_SECRET,
            redis_url=infrastructure.redis_url,
            # The API client's base URL, so that the link in a verification email opens through it.
            public_url="http://bookings",
        )
    )
    async with (
        FaultyLink(infrastructure.rabbitmq_host, infrastructure.rabbitmq_port) as broker,
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://bookings") as api,
        AsyncClient(base_url=infrastructure.mail_api_url) as mail,
        await aio_pika.connect(infrastructure.rabbitmq_url(ADMINISTRATOR)) as rabbitmq,
    ):
        system = System(infrastructure, broker, api, mail, rabbitmq)
        for service in Service:
            system.start(service)
        try:
            yield system
        finally:
            await system.shut_down()
