"""Fixtures for the suites that run against Postgres: a disposable database migrated to head and
emptied after every test, a Redis for the rate limits, emptied likewise, signed-in clients, and
factories for the entities most tests need."""

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, date, datetime, time, timedelta
from itertools import count
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from argon2 import PasswordHasher, profiles
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from redis.asyncio import Redis
from sqlalchemy import Connection, delete, inspect, make_url, select, text
from sqlalchemy.ext.asyncio import create_async_engine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from holdfast.bookings.core import rate_limits, security
from holdfast.bookings.core.config import ApiSettings
from holdfast.bookings.main import create_app
from holdfast.bookings.repositories.records import Base
from holdfast.bookings.services import events, jobs, payments
from holdfast.messaging import inbox
from holdfast.messaging.envelope import Envelope, sender_of
from holdfast.messaging.jobs import run_next_job
from holdfast.messaging.records import JobRecord, OutboxRecord

WORKER_HANDLERS = jobs.HANDLERS | payments.HANDLERS
"""What the worker runs: the service's own jobs, and the payments service's outcomes."""
# The images Compose runs, digests included, so that the suite tests exactly them.
COMPOSE = (Path(__file__).parents[3] / "compose.yaml").read_text(encoding="utf-8")
[POSTGRES_IMAGE] = set(re.findall(r"image: (postgres:\S+)", COMPOSE))
[REDIS_IMAGE] = set(re.findall(r"image: (redis:\S+)", COMPOSE))
POSTGRES_ROLES = Path(__file__).parents[3] / "deploy" / "postgres" / "roles.sql"
PYPROJECT_PATH = Path(__file__).parents[1] / "pyproject.toml"
JWT_SECRET = "a-secret-used-only-by-the-test-suite"
PUBLIC_URL = "http://test"
"""Where the suite's apps say clients reach them: the clients' own base URL, so that a link the
API emails opens through them."""
PASSWORD = "correct horse battery staple"
TIMEZONE = "Europe/Amsterdam"
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
BOOKING_DAYS_AHEAD = 7  # Inside the booking horizon, and never in the past.
LOCK_WAIT_SECONDS = 10

type Json = dict[str, Any]
type Factory = Callable[..., Awaitable[Json]]


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Argon2's production settings make every hash take a noticeable moment, by design. The
    suite signs up hundreds of users, so it hashes with the cheapest settings instead."""
    cheapest = PasswordHasher.from_parameters(profiles.CHEAPEST)
    monkeypatch.setattr(security, "_password_hasher", cheapest)


@pytest.fixture(autouse=True)
def patient_rate_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production gives Redis half a second, and refuses a login it cannot count in time. A first
    connection through Docker on a busy machine can take longer, which would fail a test for
    the machine's sake, so the suite gives Redis a few seconds."""
    monkeypatch.setattr(rate_limits, "REDIS_TIMEOUT", timedelta(seconds=5))


@pytest.fixture(scope="session")
def superuser_url() -> Iterator[str]:
    """The test database, with the two roles deploy/postgres gives a service, migrated to head by
    its owner. Only what the suite does to the database itself connects as the superuser."""
    container = (
        PostgresContainer(POSTGRES_IMAGE, driver="asyncpg")
        .with_volume_mapping(POSTGRES_ROLES, "/docker-entrypoint-initdb.d/roles.sql")
        .with_env("OWNER_PASSWORD", "owner")
        .with_env("APP_PASSWORD", "app")
    )
    with container as postgres:
        url = postgres.get_connection_url()
        command.upgrade(_alembic_config(url), "head")
        yield url


@pytest.fixture(scope="session")
def owner_url(superuser_url: str) -> str:
    """The database as its migrations connect to it: as the role that owns it."""
    return _as_role("owner", superuser_url)


@pytest.fixture(scope="session")
def database_url(superuser_url: str) -> str:
    """The database as the API and the worker connect to it: as the role that may only read and
    write rows."""
    return _as_role("app", superuser_url)


def _as_role(role: str, superuser_url: str) -> str:
    """The database's URL for its owner or its app role, whose password is its name."""
    url = make_url(superuser_url)
    role_url = url.set(username=f"{url.database}_{role}", password=role)
    return role_url.render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    with RedisContainer(REDIS_IMAGE) as redis:
        yield f"redis://{redis.get_container_host_ip()}:{redis.get_exposed_port(redis.port)}/0"


@pytest.fixture
async def alembic_config(superuser_url: str) -> AsyncIterator[Config]:
    """Runs migrations against the test database. Alembic's env.py starts an event loop of its
    own, so async tests call its commands through asyncio.to_thread. A test that fails while
    the database is at another revision would break every test after it, so the schema is
    rebuilt from scratch afterwards."""
    config = _alembic_config(superuser_url)
    yield config
    engine = create_async_engine(superuser_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("DROP SCHEMA public CASCADE"))
            # As Postgres makes it in a new database.
            await connection.execute(text("CREATE SCHEMA public AUTHORIZATION pg_database_owner"))
            await connection.execute(text("GRANT USAGE ON SCHEMA public TO PUBLIC"))
    finally:
        await engine.dispose()
    await asyncio.to_thread(command.upgrade, config, "head")


def _alembic_config(superuser_url: str) -> Config:
    config = Config(toml_file=str(PYPROJECT_PATH))
    config.attributes["database_url"] = _as_role("owner", superuser_url)
    return config


def _client(app: FastAPI, headers: dict[str, str] | None = None) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers)


@pytest.fixture
async def app(database_url: str, redis_url: str) -> AsyncIterator[FastAPI]:
    app = create_app(
        ApiSettings(
            database_url=database_url,
            jwt_secret=JWT_SECRET,
            redis_url=redis_url,
            public_url=PUBLIC_URL,
        )
    )
    async with app.router.lifespan_context(app):
        yield app
        async with app.state.engine.begin() as connection:
            await connection.run_sync(_empty_all_tables)
    # So that the requests of one test count against no limit in the next.
    async with Redis.from_url(redis_url) as redis:
        await redis.flushdb()


def _empty_all_tables(connection: Connection) -> None:
    """Delete the rows of every table the records describe that exists, those that refer to
    another table's first, since the API's role may not truncate one. A migration test can leave
    the schema at an older revision, without the newer tables, until its own cleanup rebuilds
    the schema."""
    existing = set(inspect(connection).get_table_names())
    for table in reversed(Base.metadata.sorted_tables):
        if table.name in existing:
            connection.execute(delete(table))


@pytest.fixture
def stored_jobs(app: FastAPI) -> Callable[[], Awaitable[list[JobRecord]]]:
    """Every job in the table, dead ones included, the earliest due first."""

    async def stored_jobs() -> list[JobRecord]:
        async with app.state.sessions() as session:
            return list(await session.scalars(select(JobRecord).order_by(JobRecord.run_at)))

    return stored_jobs


@pytest.fixture
def published(app: FastAPI) -> Callable[[], Awaitable[list[tuple[str, Json]]]]:
    """The messages about bookings waiting in the outbox, events and commands alike, the oldest
    first, each as its type and data. The verification emails that registering sends are left
    out: every user the suite registers sends one."""

    async def published() -> list[tuple[str, Json]]:
        async with app.state.sessions() as session:
            rows = await session.scalars(
                select(OutboxRecord)
                .where(OutboxRecord.type != events.VERIFICATION_REQUESTED)
                .order_by(OutboxRecord.id)
            )
            return [(row.type, row.data) for row in rows]

    return published


@pytest.fixture
def receive(app: FastAPI) -> Callable[[str, Json, datetime], Awaitable[None]]:
    """Store a message, sent by the service its type names, as the worker's consumer does when one
    arrives, each time as a new message, so that the inbox lets every copy through."""

    async def receive(message_type: str, data: Json, now: datetime) -> None:
        envelope = Envelope(id=uuid4(), type=message_type, time=now, data=data)
        body = envelope.model_dump_json().encode()
        async with app.state.sessions() as session, session.begin():
            await inbox.receive(session, body, sender_of(message_type), now)

    return receive


@pytest.fixture
def settle(
    app: FastAPI, receive: Callable[[str, Json, datetime], Awaitable[None]]
) -> Callable[..., Awaitable[bool]]:
    """Have the payments service's outcome for a booking arrive, such as charge_succeeded, then run
    every job due by `now`, the most overdue first, as the worker would. The outcome arrives at
    `received_at`, so an outcome that arrived before a hold ran out runs before its expiry. `now`
    is the present moment unless given, and `received_at` is `now`. Returns whether a job ran."""

    async def settle(
        outcome: str,
        booking: Json,
        now: datetime | None = None,
        received_at: datetime | None = None,
    ) -> bool:
        now = now or datetime.now(UTC)
        data = {"organisation_id": booking["organisation_id"], "booking_id": booking["id"]}
        await receive(f"payments.{outcome}", data, received_at or now)
        ran = False
        while await run_next_job(app.state.sessions, WORKER_HANDLERS, now):
            ran = True
        return ran

    return settle


@pytest.fixture
async def until_a_query_waits_for_a_lock(
    superuser_url: str,
) -> AsyncIterator[Callable[..., Awaitable[None]]]:
    """Wait until a query is blocked on a lock, such as one that the test's open transaction
    holds, so the test knows a concurrent request has reached that point. Given a number, wait
    until at least that many queries are blocked. It watches on a connection of its own, so
    requests that hold every pooled connection while they wait cannot keep it waiting too, and as
    the superuser, who sees what every role's queries wait for, a migration's among them."""
    engine = create_async_engine(superuser_url)

    async def until_a_query_waits_for_a_lock(at_least: int = 1) -> None:
        async with engine.connect() as connection, asyncio.timeout(LOCK_WAIT_SECONDS):
            while True:
                waiting = await connection.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                        " AND backend_type = 'client backend' AND wait_event_type = 'Lock'"
                    )
                )
                if waiting is not None and waiting >= at_least:
                    return
                await connection.rollback()  # the next count takes a fresh snapshot
                await asyncio.sleep(0.05)

    yield until_a_query_waits_for_a_lock
    await engine.dispose()


@pytest.fixture
async def anonymous_client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with _client(app) as client:
        yield client


@pytest.fixture
async def client_without_database() -> AsyncIterator[AsyncClient]:
    # Nothing listens on port 1, so every connection attempt fails.
    app = create_app(
        ApiSettings(
            database_url="postgresql+asyncpg://holdfast:holdfast@127.0.0.1:1/holdfast",
            jwt_secret=JWT_SECRET,
            redis_url="redis://127.0.0.1:1/0",
            public_url=PUBLIC_URL,
        )
    )
    async with app.router.lifespan_context(app), _client(app) as client:
        yield client


@pytest.fixture
def verification_link(app: FastAPI) -> Callable[[str], Awaitable[str]]:
    """The latest link the API sent an address to verify it, read from the message in the outbox
    that carries it to the notifications service."""

    async def verification_link(email: str) -> str:
        async with app.state.sessions() as session:
            data = await session.scalar(
                select(OutboxRecord.data)
                .where(
                    OutboxRecord.type == events.VERIFICATION_REQUESTED,
                    OutboxRecord.data["recipient"].astext == email,
                )
                .order_by(OutboxRecord.id.desc())
                .limit(1)
            )
        assert data is not None, f"No verification email went to {email}"
        return str(data["link"])

    return verification_link


@pytest.fixture
def create_user(
    anonymous_client: AsyncClient, verification_link: Callable[[str], Awaitable[str]]
) -> Factory:
    """Register and log in a user, who opens the link emailed to them unless told not to. The
    result carries their tokens and an Authorization header."""

    async def create_user(email: str = "ada@example.com", verified: bool = True) -> Json:
        credentials = {"email": email, "password": PASSWORD}
        registered = await anonymous_client.post("/auth/register", json=credentials)
        assert registered.status_code == 201, registered.text
        if verified:
            opened = await anonymous_client.get(await verification_link(email))
            assert opened.status_code == 200, opened.text
        tokens = (await anonymous_client.post("/auth/login", json=credentials)).json()
        account: Json = registered.json()
        return account | {
            "headers": {"Authorization": f"Bearer {tokens['access_token']}"},
            "refresh_token": tokens["refresh_token"],
        }

    return create_user


@pytest.fixture
async def user(create_user: Factory) -> Json:
    """The user most tests act as. They create, and so own, the default organisation."""
    return await create_user()


@pytest.fixture
async def client(app: FastAPI, user: Json) -> AsyncIterator[AsyncClient]:
    """A client signed in as `user`."""
    async with _client(app, user["headers"]) as client:
        yield client


@pytest.fixture
def create(client: AsyncClient) -> Callable[[str, Json], Awaitable[Json]]:
    """POST a body as `user` and return the created entity, failing unless it was created."""

    async def create(path: str, body: Json) -> Json:
        response = await client.post(path, json=body)
        assert response.status_code == 201, response.text
        created: Json = response.json()
        return created

    return create


@pytest.fixture
def location_request() -> Json:
    """A location open 08:00 to 18:00 every day, so tests can book on any day."""
    return {
        "name": "Central",
        "address": "Damrak 1, Amsterdam",
        "timezone": TIMEZONE,
        "opening_hours": {day: {"opens_at": "08:00", "closes_at": "18:00"} for day in WEEKDAYS},
    }


@pytest.fixture
def resource_request() -> Json:
    return {"name": "Room 1", "kind": "meeting_room", "capacity": 6, "hourly_price": 2000}


@pytest.fixture
def create_organisation(create: Callable[[str, Json], Awaitable[Json]]) -> Factory:
    async def create_organisation(**fields: Any) -> Json:
        body = {"name": "Acme Cowork", "slug": "acme", "currency": "EUR"} | fields
        return await create("/organisations", body)

    return create_organisation


@pytest.fixture
def create_location(
    create: Callable[[str, Json], Awaitable[Json]], location_request: Json
) -> Factory:
    async def create_location(organisation_id: str, **fields: Any) -> Json:
        path = f"/organisations/{organisation_id}/locations"
        return await create(path, location_request | fields)

    return create_location


@pytest.fixture
def create_resource(
    create: Callable[[str, Json], Awaitable[Json]], resource_request: Json
) -> Factory:
    async def create_resource(organisation_id: str, location_id: str, **fields: Any) -> Json:
        path = f"/organisations/{organisation_id}/locations/{location_id}/resources"
        return await create(path, resource_request | fields)

    return create_resource


@pytest.fixture
def add_member(create: Callable[[str, Json], Awaitable[Json]], create_user: Factory) -> Factory:
    """Sign up a new user and have `user` add them to an organisation with the given role."""
    numbers = count(1)

    async def add_member(organisation_id: str, role: str) -> Json:
        member = await create_user(email=f"{role}-{next(numbers)}@example.com")
        await create(
            f"/organisations/{organisation_id}/members", {"email": member["email"], "role": role}
        )
        return member

    return add_member


@pytest.fixture
async def organisation(create_organisation: Factory) -> Json:
    return await create_organisation()


@pytest.fixture
async def location(create_location: Factory, organisation: Json) -> Json:
    return await create_location(organisation["id"])


@pytest.fixture
async def resource(create_resource: Factory, organisation: Json, location: Json) -> Json:
    """A meeting room that costs something, so its bookings are held until confirmed."""
    return await create_resource(organisation["id"], location["id"])


@pytest.fixture
async def free_resource(create_resource: Factory, organisation: Json, location: Json) -> Json:
    """A desk that costs nothing, so its bookings are confirmed at once."""
    return await create_resource(
        organisation["id"], location["id"], name="Desk 1", kind="desk", capacity=1, hourly_price=0
    )


def _days_from_today(days: int) -> date:
    return datetime.now(ZoneInfo(TIMEZONE)).date() + timedelta(days=days)


@pytest.fixture
def booking_day() -> date:
    return _days_from_today(BOOKING_DAYS_AHEAD)


@pytest.fixture
def at() -> Callable[..., str]:
    """ISO timestamp of a wall-clock time at the location, on the booking day by default."""

    def at(clock_time: str, days_ahead: int = BOOKING_DAYS_AHEAD) -> str:
        day = _days_from_today(days_ahead)
        return datetime.combine(day, time.fromisoformat(clock_time), ZoneInfo(TIMEZONE)).isoformat()

    return at


@pytest.fixture
def pay(client: AsyncClient) -> Callable[..., Awaitable[Response]]:
    """Pay for a booking with a card, as `user` or as whoever the headers sign in. Only the
    outcome that comes back decides what happens, whatever the card."""

    async def pay(
        booking: Json, card: str = "pm_card_ok", headers: dict[str, str] | None = None
    ) -> Response:
        return await client.post(
            f"/organisations/{booking['organisation_id']}/bookings/{booking['id']}/pay",
            json={"payment_method": card},
            headers=headers,
        )

    return pay


@pytest.fixture
def book(
    client: AsyncClient, organisation: Json, resource: Json, at: Callable[..., str]
) -> Callable[..., Awaitable[Response]]:
    """Book the default resource, or the one given, as `user` or as whoever the headers sign in.
    Other headers, such as an Idempotency-Key, are sent along."""

    async def book(
        start: str,
        end: str,
        days_ahead: int = BOOKING_DAYS_AHEAD,
        headers: dict[str, str] | None = None,
        resource_id: str | None = None,
    ) -> Response:
        return await client.post(
            f"/organisations/{organisation['id']}/resources/{resource_id or resource['id']}"
            "/bookings",
            json={"start": at(start, days_ahead), "end": at(end, days_ahead)},
            headers=headers,
        )

    return book
