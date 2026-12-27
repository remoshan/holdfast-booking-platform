"""Fixtures for the suites that need a server: a disposable Postgres migrated to head and emptied
after every test, a RabbitMQ broker with Compose's users, and a mail catcher whose inbox starts
empty."""

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from httpx import AsyncClient
from sqlalchemy import Connection, delete, inspect, make_url, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy, LogMessageWaitStrategy

from holdfast.messaging.records import JobRecord
from holdfast.notifications.mail import Mailer
from holdfast.notifications.records import Base

# The images Compose runs, digests included, so that the suite tests exactly them.
COMPOSE = (Path(__file__).parents[3] / "compose.yaml").read_text(encoding="utf-8")
[POSTGRES_IMAGE] = set(re.findall(r"image: (postgres:\S+)", COMPOSE))
[RABBITMQ_IMAGE] = set(re.findall(r"image: (rabbitmq:\S+)", COMPOSE))
[MAILPIT_IMAGE] = set(re.findall(r"image: (axllent/mailpit:\S+)", COMPOSE))
POSTGRES_ROLES = Path(__file__).parents[3] / "deploy" / "postgres" / "roles.sql"
RABBITMQ_PORT = 5672
# A display name with a comma must be quoted, or the From header splits into two addresses.
MAIL_FROM = '"Holdfast, Inc." <bookings@example.com>'
PYPROJECT_PATH = Path(__file__).parents[1] / "pyproject.toml"
RABBITMQ_CONFIG = Path(__file__).parents[3] / "deploy" / "rabbitmq"

type Json = dict[str, Any]
type Sessions = async_sessionmaker[AsyncSession]
type BrokerUrl = Callable[[str], str]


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
def database_url(superuser_url: str) -> str:
    """The database as the worker connects to it: as the role that may only read and
    write rows."""
    return _as_role("app", superuser_url)


def _as_role(role: str, superuser_url: str) -> str:
    """The database's URL for its owner or its app role, whose password is its name."""
    url = make_url(superuser_url)
    role_url = url.set(username=f"{url.database}_{role}", password=role)
    return role_url.render_as_string(hide_password=False)


@pytest.fixture
async def alembic_config(superuser_url: str) -> AsyncIterator[Config]:
    """Runs migrations against the test database, through asyncio.to_thread: Alembic's env.py
    starts an event loop of its own. The schema is rebuilt from scratch afterwards."""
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


@pytest.fixture
async def sessions(database_url: str) -> AsyncIterator[Sessions]:
    engine = create_async_engine(database_url)
    yield async_sessionmaker(engine)
    async with engine.begin() as connection:
        await connection.run_sync(_empty_all_tables)
    await engine.dispose()


def _empty_all_tables(connection: Connection) -> None:
    """Delete the rows of every table the records describe that exists, since the role may not
    truncate one. A migration test can leave the schema without them until its own cleanup
    rebuilds it."""
    existing = set(inspect(connection).get_table_names())
    for table in reversed(Base.metadata.sorted_tables):
        if table.name in existing:
            connection.execute(delete(table))


@pytest.fixture
def stored_jobs(sessions: Sessions) -> Callable[[], Awaitable[list[JobRecord]]]:
    """Every job in the table, dead ones included, the earliest due first."""

    async def stored_jobs() -> list[JobRecord]:
        async with sessions() as session:
            return list(await session.scalars(select(JobRecord).order_by(JobRecord.run_at)))

    return stored_jobs


@pytest.fixture(scope="session")
def rabbitmq_url() -> Iterator[BrokerUrl]:
    """The broker's URL for one of Compose's users: the administrator, holdfast, or a service's
    own user, allowed only what the service does. Each password is the user's name."""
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


@pytest.fixture(scope="session")
def mailpit() -> Iterator[DockerContainer]:
    container = (
        DockerContainer(MAILPIT_IMAGE)
        .with_exposed_ports(1025, 8025)
        .waiting_for(HttpWaitStrategy(8025, "/readyz"))
    )
    with container:
        yield container


@pytest.fixture
def mailer(mailpit: DockerContainer) -> Mailer:
    """Sends email to the mail catcher."""
    return Mailer(mailpit.get_container_host_ip(), mailpit.get_exposed_port(1025), MAIL_FROM)


@pytest.fixture
async def inbox(mailpit: DockerContainer) -> AsyncIterator[Callable[[], Awaitable[list[Json]]]]:
    """Read the emails that arrived during the test, newest first. It starts empty."""
    api_url = f"http://{mailpit.get_container_host_ip()}:{mailpit.get_exposed_port(8025)}"
    async with AsyncClient(base_url=api_url) as api:
        (await api.delete("/api/v1/messages")).raise_for_status()

        async def inbox() -> list[Json]:
            messages: list[Json] = (
                (await api.get("/api/v1/messages")).raise_for_status().json()["messages"]
            )
            return messages

        yield inbox
