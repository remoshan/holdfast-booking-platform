"""The system under test: the three services, running in one process.

The booking service's API and a worker of each service run against real PostgreSQL, RabbitMQ,
Redis and Mailpit. `Booker` drives them through the API. `System` reads the results directly
from the databases and from Mailpit.
"""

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

# The longest a test waits for the system to reach a state.
WAIT_SECONDS = 30
# How long the workers may take to finish their current work before shut_down() cancels them.
STOP_SECONDS = 5
CHECK_INTERVAL = 0.1
# The system counts as settled after this many checks in a row find no pending work.
QUIET_CHECKS = 3
# A job due within this time is pending work, such as a retry or the expiry of a short hold. A
# job due later, such as a reminder, is not.
SOON = timedelta(seconds=2)
# The statement that the README gives operators for replaying a dead job.
REPLAY = text("UPDATE jobs SET status = 'queued', attempts = 0, run_at = now() WHERE id = :id")
JWT_SECRET = "a-secret-used-only-by-the-saga-suite"
PASSWORD = "correct horse battery staple"
# The part of a verification email's Message-ID before the first dot.
VERIFICATION_EMAIL = "email_verification"
MAIL_FROM = "Holdfast <bookings@example.com>"
TIMEZONE = "Europe/Amsterdam"
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
OPENING_HOUR, CLOSING_HOUR = 8, 18
# Days from today to the booker's first booking: in the future and within the 30-day horizon.
FIRST_DAY_AHEAD = 7


class Service(StrEnum):
    BOOKINGS = auto()
    PAYMENTS = auto()
    NOTIFICATIONS = auto()


QUEUES = {
    Service.BOOKINGS: bookings_worker.QUEUE,
    Service.PAYMENTS: payments_worker.QUEUE,
    Service.NOTIFICATIONS: notifications_worker.QUEUE,
}
# The tables of each service's database.
RECORDS = {
    Service.BOOKINGS: BookingsBase,
    Service.PAYMENTS: PaymentsBase,
    Service.NOTIFICATIONS: NotificationsBase,
}
# The services that send messages and therefore have an outbox.
PUBLISHERS = (Service.BOOKINGS, Service.PAYMENTS)
# Compose's broker configuration (exchange, queues, bindings, users and limits), which the
# suite's broker loads as well.
RABBITMQ_CONFIG = Path(__file__).parents[2] / "deploy" / "rabbitmq"
# Where the broker's container holds the definitions that it imports at start-up.
BROKER_DEFINITIONS = "/etc/rabbitmq/definitions.json"
# The broker's administrator, which the suite uses to inspect and purge the queues. Each
# service logs in as a user named after the service.
ADMINISTRATOR = "holdfast"


@dataclass(frozen=True, slots=True)
class Infrastructure:
    """The addresses of the databases, the broker, the mail catcher and Redis."""

    database_urls: Mapping[Service, str]
    rabbitmq_host: str
    rabbitmq_port: int
    smtp_host: str
    smtp_port: int
    mail_api_url: str
    redis_url: str

    def rabbitmq_url(self, user: str) -> str:
        """Return the broker's URL for one of Compose's users, whose password is the user's name."""
        return f"amqp://{user}:{user}@{self.rabbitmq_host}:{self.rabbitmq_port}/"


@dataclass(frozen=True, slots=True)
class BookingState:
    status: str
    payment_status: str | None
    price: int
    hold_expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class Charge:
    """A booking's charge in the ledger of the payments service."""

    status: str
    amount: int


@dataclass(frozen=True, slots=True)
class ProviderCharge:
    """A booking's charge as the simulated provider stores it."""

    succeeded: bool
    refunded: bool
    amount: int


class Booker:
    """A verified member who owns an organisation with one meeting room.

    The methods drive the system through the API. Each new booking is for the room's next free
    hour, starting a week ahead.
    """

    def __init__(
        self, api: AsyncClient, headers: dict[str, str], organisation_id: str, resource_id: str
    ) -> None:
        self._api = api
        self._headers = headers
        self._organisation = f"/organisations/{organisation_id}"
        self._bookings = f"{self._organisation}/resources/{resource_id}/bookings"
        self._hours = count()

    async def book(self, headers: dict[str, str] | None = None) -> Json:
        """Book the room's next free hour for 20.00 EUR, with optional extra request headers."""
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
        """Request the hour of an earlier booking again and return the response."""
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
    """The running services.

    A test drives them through a booker and injected faults, waits until they settle and reads
    what each service stored.
    """

    def __init__(
        self,
        infrastructure: Infrastructure,
        broker: FaultyLink,
        api: AsyncClient,
        mail: AsyncClient,
        rabbitmq: AbstractConnection,
    ) -> None:
        self.infrastructure = infrastructure
        # Every worker connects to RabbitMQ through this link, which a test can cut.
        self.broker = broker
        self._api = api
        self._mail = mail
        self._rabbitmq = rabbitmq
        self._engines = {
            service: create_async_engine(url)
            for service, url in infrastructure.database_urls.items()
        }
        self._stopping = asyncio.Event()
        self._workers: defaultdict[Service, list[asyncio.Task[None]]] = defaultdict(list)
        # The services whose workers a test has killed.
        self.crashed: set[Service] = set()

    def start(self, service: Service) -> None:
        """Start one more worker of the service."""
        self._workers[service].append(asyncio.create_task(self._run(service)))

    async def crash(self, service: Service) -> int:
        """Cancel every worker of the service as if its process had been killed.

        Open transactions roll back without recording an attempt, and RabbitMQ requeues
        unacknowledged deliveries. Returns the number of workers, so that a test can restart as
        many.
        """
        self.crashed.add(service)
        workers = self._workers.pop(service, [])
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        return len(workers)

    async def sign_up_booker(self) -> Booker:
        """Register a member, verify their email and create an organisation with a meeting room.

        The room costs 20.00 EUR an hour and is open from 08:00 to 18:00 every day.
        """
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
        """Request the health endpoint, as the health check of the staging proxy does."""
        response = await self._api.get("/health")
        assert response.status_code == 200, response.text

    async def replay_dead_jobs(self, service: Service) -> None:
        """Requeue every dead job of the service, as an operator would."""
        async with self._engines[service].begin() as connection:
            dead = await connection.scalars(
                select(JobRecord.id).where(JobRecord.status == JobStatus.DEAD)
            )
            for job_id in dead.all():
                await connection.execute(REPLAY, {"id": job_id})

    async def settle(self) -> None:
        """Wait until the system has no pending work for QUIET_CHECKS checks in a row."""
        quiet = 0
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                while quiet < QUIET_CHECKS:
                    quiet = 0 if await self.pending_work() else quiet + 1
                    await asyncio.sleep(CHECK_INTERVAL)
        except TimeoutError:
            raise AssertionError(
                f"The system did not settle in time: {await self.pending_work()}"
            ) from None

    async def wait_for_state(self, booking: Json, status: str, payment_status: str | None) -> None:
        """Wait until the booking has the given status and payment status."""
        expected = (status, payment_status)

        async def is_reached() -> bool:
            return await self.state(booking) == expected

        await self.eventually(is_reached, f"the booking to become {status}/{payment_status}")

    async def eventually(self, condition: Callable[[], Awaitable[bool]], what: str) -> None:
        """Wait until the condition holds. `what` names it in the failure message."""
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                while True:
                    if await condition():
                        return
                    await asyncio.sleep(CHECK_INTERVAL)
        except TimeoutError:
            raise AssertionError(f"Timed out waiting for {what}") from None

    async def wait_for(self, event: asyncio.Event) -> None:
        """Wait for an event that an injected fault sets, such as Gate.reached."""
        async with asyncio.timeout(WAIT_SECONDS):
            await event.wait()

    async def state(self, booking: Json) -> tuple[str, str | None]:
        """Return the booking's status and payment status."""
        state = (await self.bookings())[booking["id"]]
        return state.status, state.payment_status

    async def emails(self, booking: Json) -> list[str]:
        """Return the sorted kinds of the emails sent about the booking, such as confirmed."""
        return sorted(kind for kind, about in await self.sent_emails() if about == booking["id"])

    async def pending_work(self) -> list[str]:
        """Return what the system has left to do, or an empty list once it has settled.

        This covers messages in the outboxes and queues, and jobs that are due soon, running
        ones included. Due times are compared with this process's clock, as in the workers' job
        loops, not with the database's.
        """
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

    async def provider_charges(self) -> dict[str, ProviderCharge]:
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
        """Return the kind and status of each job that has failed: queued for a retry, or dead."""
        async with self._engines[service].connect() as connection:
            rows = await connection.execute(
                select(JobRecord.kind, JobRecord.status).where(
                    or_(JobRecord.attempts > 0, JobRecord.status == JobStatus.DEAD)
                )
            )
            return [(row.kind, str(row.status)) for row in rows]

    async def outbox(self, service: Service) -> list[str]:
        """Return the types of the messages in the service's outbox."""
        async with self._engines[service].connect() as connection:
            return list(await connection.scalars(select(OutboxRecord.type)))

    async def sent_emails(self) -> list[tuple[str, str]]:
        """Return the kind and booking id of every email about a booking, read from its Message-ID.

        The booker's verification email is left out.
        """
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
        """Wait for the verification email to the recipient and return its link.

        The booking service's worker publishes the request, and the notifications service sends
        the email.
        """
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
        """Stop the workers and clear all state for the next test.

        Workers that are busy after STOP_SECONDS are cancelled. The databases, queues, mail
        catcher and rate limits are emptied before an exception from a worker is raised, so the
        next test starts clean.
        """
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
                # Deletes in reverse dependency order, because the app role may not truncate.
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
        # Logs in as the service's own user, through the link that a test can cut.
        broker = f"amqp://{service}:{service}@127.0.0.1:{self.broker.port}/"
        match service:
            case Service.BOOKINGS:
                settings = BookingsSettings(database_url=url, rabbitmq_url=broker)
                await bookings_worker.run_worker(settings, self._stopping)
            case Service.PAYMENTS:
                # Overrides failure settings exported by the developer's shell.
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
        """Return how many messages in the queue have not been delivered to a consumer."""
        channel = await self._rabbitmq.channel()
        try:
            declared = await channel.declare_queue(queue, passive=True)
        finally:
            await channel.close()
        return declared.declaration_result.message_count or 0


@asynccontextmanager
async def running(infrastructure: Infrastructure) -> AsyncIterator[System]:
    """Run the API and one worker of each service during the block, then stop them.

    All state is cleared afterwards for the next test.
    """
    app = create_app(
        ApiSettings(
            database_url=infrastructure.database_urls[Service.BOOKINGS],
            jwt_secret=JWT_SECRET,
            redis_url=infrastructure.redis_url,
            # Matches the base URL of the API client, which opens the link in the verification
            # email.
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
