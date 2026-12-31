"""Fixtures for the suites that run against Postgres and Redis.

The database is migrated when a test first needs it. Every test that uses the app leaves the
tables and Redis empty.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Iterator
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
from tests.support import (
    JWT_SECRET,
    PASSWORD,
    At,
    Book,
    Create,
    Factory,
    Json,
    Pay,
    Published,
    Receive,
    Settle,
    StoredJobs,
    VerificationLink,
    WaitForBlockedQueries,
    booking_path,
)

# The worker's handlers: the service's own jobs and the payments service's outcomes.
WORKER_HANDLERS = jobs.HANDLERS | payments.HANDLERS
# The images that Compose runs, digests included, so that the suite tests the same versions.
COMPOSE = (Path(__file__).parents[3] / "compose.yaml").read_text(encoding="utf-8")
[POSTGRES_IMAGE] = set(re.findall(r"image: (postgres:\S+)", COMPOSE))
[REDIS_IMAGE] = set(re.findall(r"image: (redis:\S+)", COMPOSE))
POSTGRES_ROLES = Path(__file__).parents[3] / "deploy" / "postgres" / "roles.sql"
PYPROJECT_PATH = Path(__file__).parents[1] / "pyproject.toml"
# Also the base URL of the test clients, so that they can open the links that the API emails.
PUBLIC_URL = "http://test"
TIMEZONE = "Europe/Amsterdam"
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
BOOKING_DAYS_AHEAD = 7  # Inside the booking horizon, and never in the past.
LOCK_WAIT_SECONDS = 10


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hash passwords with the cheapest Argon2 settings: the suite registers hundreds of users."""
    cheapest = PasswordHasher.from_parameters(profiles.CHEAPEST)
    monkeypatch.setattr(security, "_password_hasher", cheapest)


@pytest.fixture(autouse=True)
def generous_redis_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow Redis 5 seconds instead of 0.5.

    A first connection through Docker on a busy machine can exceed the production timeout, and
    logins would then be refused.
    """
    monkeypatch.setattr(rate_limits, "REDIS_TIMEOUT", timedelta(seconds=5))


@pytest.fixture(scope="session")
def superuser_url() -> Iterator[str]:
    """Start PostgreSQL with the deploy/postgres roles, migrate it and yield its superuser's URL.

    Only the suite's own set-up and clean-up, and wait_for_blocked_queries, connect as the
    superuser.
    """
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
    """URL for the owner role, which runs the migrations."""
    return _as_role("owner", superuser_url)


@pytest.fixture(scope="session")
def database_url(superuser_url: str) -> str:
    """URL for the app role, which the API and worker use and which can only read and write rows."""
    return _as_role("app", superuser_url)


def _as_role(role: str, superuser_url: str) -> str:
    """Return the database URL for a role, "owner" or "app", whose password is the same word."""
    url = make_url(superuser_url)
    role_url = url.set(username=f"{url.database}_{role}", password=role)
    return role_url.render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    with RedisContainer(REDIS_IMAGE) as redis:
        yield f"redis://{redis.get_container_host_ip()}:{redis.get_exposed_port(redis.port)}/0"


@pytest.fixture
async def alembic_config(superuser_url: str) -> AsyncIterator[Config]:
    """Alembic's configuration for the test database, whose schema is rebuilt afterwards.

    Alembic's env.py starts its own event loop, so async tests run its commands through
    asyncio.to_thread.
    """
    config = _alembic_config(superuser_url)
    yield config
    # A failed test can leave the database at an older revision, which would break the later tests.
    engine = create_async_engine(superuser_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("DROP SCHEMA public CASCADE"))
            # Restores the default owner and privileges of a new database.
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
    return AsyncClient(transport=ASGITransport(app=app), base_url=PUBLIC_URL, headers=headers)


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
    # The requests of one test must not count against the limits of the next.
    async with Redis.from_url(redis_url) as redis:
        await redis.flushdb()


def _empty_all_tables(connection: Connection) -> None:
    """Delete all rows of the tables that exist.

    The app role may not truncate, and a migration test can leave the schema without some of
    the tables until its clean-up rebuilds it.
    """
    existing = set(inspect(connection).get_table_names())
    for table in reversed(Base.metadata.sorted_tables):
        if table.name in existing:
            connection.execute(delete(table))


@pytest.fixture
def stored_jobs(app: FastAPI) -> StoredJobs:
    """A function that returns every stored job, dead ones included, in order of due time."""

    async def stored_jobs() -> list[JobRecord]:
        async with app.state.sessions() as session:
            return list(await session.scalars(select(JobRecord).order_by(JobRecord.run_at)))

    return stored_jobs


@pytest.fixture
def published(app: FastAPI) -> Published:
    """A function that returns the type and data of each message in the outbox, oldest first.

    Verification emails are left out, because every user that the suite registers causes one.
    """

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
def receive(app: FastAPI) -> Receive:
    """A function that stores a message as the worker's consumer does on delivery.

    Each call uses a new message id, so the inbox does not drop it as a duplicate.
    """

    async def receive(message_type: str, data: Json, now: datetime) -> None:
        envelope = Envelope(id=uuid4(), type=message_type, time=now, data=data)
        body = envelope.model_dump_json().encode()
        async with app.state.sessions() as session, session.begin():
            await inbox.receive(session, body, sender_of(message_type), now)

    return receive


@pytest.fixture
def settle(app: FastAPI, receive: Receive) -> Settle:
    """A function that delivers a payment outcome and runs every job due by `now`.

    Jobs run in order of due time, so an outcome received before a hold expires runs before the
    expiry. `now` defaults to the current time and `received_at` to `now`. The function returns
    whether a job ran.
    """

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
async def wait_for_blocked_queries(superuser_url: str) -> AsyncIterator[WaitForBlockedQueries]:
    """A function that waits until at least the given number of queries are blocked on a lock.

    When it returns, the test's concurrent requests have reached the lock. The function has a
    separate connection, because blocked requests can occupy the whole pool, and connects as
    the superuser, who can see the queries of every role.
    """
    engine = create_async_engine(superuser_url)

    async def wait_for_blocked_queries(at_least: int = 1) -> None:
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
                await connection.rollback()  # The next count takes a fresh snapshot.
                await asyncio.sleep(0.05)

    yield wait_for_blocked_queries
    await engine.dispose()


@pytest.fixture
async def anonymous_client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with _client(app) as client:
        yield client


@pytest.fixture
async def client_without_database() -> AsyncIterator[AsyncClient]:
    # Nothing listens on port 1, so every connection is refused.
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
def verification_link(app: FastAPI) -> VerificationLink:
    """A function that returns the latest verification link sent to an address, from the outbox."""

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
def create_user(anonymous_client: AsyncClient, verification_link: VerificationLink) -> Factory:
    """A function that registers and logs in a user, with a verified email address by default.

    The result also holds the user's Authorization header and refresh token.
    """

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
    """The user that most tests act as, and the owner of the default organisation."""
    return await create_user()


@pytest.fixture
async def client(app: FastAPI, user: Json) -> AsyncIterator[AsyncClient]:
    """A client signed in as `user`."""
    async with _client(app, user["headers"]) as client:
        yield client


@pytest.fixture
def create(client: AsyncClient) -> Create:
    """A function that creates an entity as `user` with a POST request, and returns it."""

    async def create(path: str, body: Json) -> Json:
        response = await client.post(path, json=body)
        assert response.status_code == 201, response.text
        created: Json = response.json()
        return created

    return create


@pytest.fixture
def location_request() -> Json:
    """A location that is open from 08:00 to 18:00 every day, so that tests can book any day."""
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
def create_organisation(create: Create) -> Factory:
    async def create_organisation(**fields: Any) -> Json:
        body = {"name": "Acme Cowork", "slug": "acme", "currency": "EUR"} | fields
        return await create("/organisations", body)

    return create_organisation


@pytest.fixture
def create_location(create: Create, location_request: Json) -> Factory:
    async def create_location(organisation_id: str, **fields: Any) -> Json:
        path = f"/organisations/{organisation_id}/locations"
        return await create(path, location_request | fields)

    return create_location


@pytest.fixture
def create_resource(create: Create, resource_request: Json) -> Factory:
    async def create_resource(organisation_id: str, location_id: str, **fields: Any) -> Json:
        path = f"/organisations/{organisation_id}/locations/{location_id}/resources"
        return await create(path, resource_request | fields)

    return create_resource


@pytest.fixture
def add_member(create: Create, create_user: Factory) -> Factory:
    """A function that registers a user and adds them to an organisation with the given role."""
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
    """A meeting room with a price, so its bookings are held until they are paid for."""
    return await create_resource(organisation["id"], location["id"])


@pytest.fixture
async def free_resource(create_resource: Factory, organisation: Json, location: Json) -> Json:
    """A free desk, so its bookings are confirmed immediately."""
    return await create_resource(
        organisation["id"], location["id"], name="Desk 1", kind="desk", capacity=1, hourly_price=0
    )


def _days_from_today(days: int) -> date:
    return datetime.now(ZoneInfo(TIMEZONE)).date() + timedelta(days=days)


@pytest.fixture
def booking_day() -> date:
    return _days_from_today(BOOKING_DAYS_AHEAD)


@pytest.fixture
def at() -> At:
    """A function that returns the ISO timestamp of a local time, on the booking day by default."""

    def at(clock_time: str, days_ahead: int = BOOKING_DAYS_AHEAD) -> str:
        day = _days_from_today(days_ahead)
        return datetime.combine(day, time.fromisoformat(clock_time), ZoneInfo(TIMEZONE)).isoformat()

    return at


@pytest.fixture
def pay(client: AsyncClient) -> Pay:
    """A function that pays for a booking, as `user` unless the headers sign in another user.

    The card does not decide the outcome: tests deliver that with `settle`.
    """

    async def pay(
        booking: Json, card: str = "pm_card_ok", headers: dict[str, str] | None = None
    ) -> Response:
        return await client.post(
            f"{booking_path(booking)}/pay", json={"payment_method": card}, headers=headers
        )

    return pay


@pytest.fixture
def book(client: AsyncClient, organisation: Json, resource: Json, at: At) -> Book:
    """A function that books a resource, `resource` by default.

    It books as `user` unless the headers sign in another user.
    """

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
