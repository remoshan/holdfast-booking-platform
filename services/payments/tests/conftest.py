"""Fixtures for the payments tests: a database, the simulated provider and a RabbitMQ broker.

The database is emptied after every test that uses `sessions`.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, delete, inspect, make_url, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from holdfast.messaging import inbox
from holdfast.messaging.envelope import Envelope, sender_of
from holdfast.messaging.records import JobRecord, OutboxRecord
from holdfast.payments.provider import Provider
from holdfast.payments.records import Base, ChargeRecord, ProviderChargeRecord
from tests.support import (
    BrokerUrl,
    Json,
    Ledger,
    ProviderCharges,
    Published,
    Receive,
    Sessions,
    StoredJobs,
)

# The images that Compose runs, digests included, so that the suite tests the same versions.
COMPOSE = (Path(__file__).parents[3] / "compose.yaml").read_text(encoding="utf-8")
[POSTGRES_IMAGE] = set(re.findall(r"image: (postgres:\S+)", COMPOSE))
[RABBITMQ_IMAGE] = set(re.findall(r"image: (rabbitmq:\S+)", COMPOSE))
POSTGRES_ROLES = Path(__file__).parents[3] / "deploy" / "postgres" / "roles.sql"
RABBITMQ_PORT = 5672
PYPROJECT_PATH = Path(__file__).parents[1] / "pyproject.toml"
RABBITMQ_CONFIG = Path(__file__).parents[3] / "deploy" / "rabbitmq"


@pytest.fixture(scope="session")
def superuser_url() -> Iterator[str]:
    """Start PostgreSQL with the deploy/postgres roles, migrate it and yield its superuser's URL.

    Only the suite's own set-up and clean-up connect as the superuser.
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
def database_url(superuser_url: str) -> str:
    """URL for the app role, which the worker uses and which can only read and write rows."""
    return _as_role("app", superuser_url)


def _as_role(role: str, superuser_url: str) -> str:
    """Return the database URL for a role, "owner" or "app", whose password is the same word."""
    url = make_url(superuser_url)
    role_url = url.set(username=f"{url.database}_{role}", password=role)
    return role_url.render_as_string(hide_password=False)


@pytest.fixture
async def alembic_config(superuser_url: str) -> AsyncIterator[Config]:
    """Alembic's configuration for the test database, whose schema is rebuilt afterwards.

    Alembic's env.py starts its own event loop, so async tests run its commands through
    asyncio.to_thread.
    """
    config = _alembic_config(superuser_url)
    yield config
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


@pytest.fixture
async def sessions(database_url: str) -> AsyncIterator[Sessions]:
    engine = create_async_engine(database_url)
    yield async_sessionmaker(engine)
    async with engine.begin() as connection:
        await connection.run_sync(_empty_all_tables)
    await engine.dispose()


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
async def provider(database_url: str) -> AsyncIterator[Provider]:
    """The simulated provider on a separate engine, as the worker builds it."""
    engine = create_async_engine(database_url)
    yield Provider(async_sessionmaker(engine))
    await engine.dispose()


@pytest.fixture
def receive(sessions: Sessions) -> Receive:
    """A function that stores a message as the worker's consumer does on delivery.

    Each call uses a new message id, so the inbox does not drop it as a duplicate.
    """

    async def receive(message_type: str, data: Json, now: datetime) -> None:
        envelope = Envelope(id=uuid4(), type=message_type, time=now, data=data)
        body = envelope.model_dump_json().encode()
        async with sessions() as session, session.begin():
            await inbox.receive(session, body, sender_of(message_type), now)

    return receive


@pytest.fixture
def stored_jobs(sessions: Sessions) -> StoredJobs:
    """A function that returns every stored job, dead ones included, in order of due time."""

    async def stored_jobs() -> list[JobRecord]:
        async with sessions() as session:
            return list(await session.scalars(select(JobRecord).order_by(JobRecord.run_at)))

    return stored_jobs


@pytest.fixture
def published(sessions: Sessions) -> Published:
    """A function that returns the type and data of each message in the outbox, oldest first."""

    async def published() -> list[tuple[str, Json]]:
        async with sessions() as session:
            rows = await session.scalars(select(OutboxRecord).order_by(OutboxRecord.id))
            return [(row.type, row.data) for row in rows]

    return published


@pytest.fixture
def ledger(sessions: Sessions) -> Ledger:
    """A function that returns every charge in the ledger, oldest first."""

    async def ledger() -> list[ChargeRecord]:
        async with sessions() as session:
            return list(
                await session.scalars(select(ChargeRecord).order_by(ChargeRecord.created_at))
            )

    return ledger


@pytest.fixture
def provider_charges(sessions: Sessions) -> ProviderCharges:
    """A function that returns every charge that the provider made or declined, oldest first."""

    async def provider_charges() -> list[ProviderChargeRecord]:
        async with sessions() as session:
            return list(
                await session.scalars(
                    select(ProviderChargeRecord).order_by(ProviderChargeRecord.created_at)
                )
            )

    return provider_charges


@pytest.fixture(scope="session")
def rabbitmq_url() -> Iterator[BrokerUrl]:
    """A function that returns the broker's URL for one of Compose's users.

    The users are `holdfast`, the administrator, and one per service with only the permissions
    it needs. Each password is the user's name.
    """
    container = (
        DockerContainer(RABBITMQ_IMAGE)
        .with_volume_mapping(RABBITMQ_CONFIG / "definitions.json", "/etc/rabbitmq/definitions.json")
        .with_volume_mapping(
            RABBITMQ_CONFIG / "rabbitmq.conf", "/etc/rabbitmq/conf.d/20-holdfast.conf"
        )
        .with_exposed_ports(RABBITMQ_PORT)
        .waiting_for(LogMessageWaitStrategy("Server startup complete"))
    )
    with container:
        host, port = container.get_container_host_ip(), container.get_exposed_port(RABBITMQ_PORT)
        yield lambda user: f"amqp://{user}:{user}@{host}:{port}/"
