"""Fixtures for the suite that runs the three services together and injects failures.

One PostgreSQL server with a database per service, RabbitMQ, Redis and Mailpit run for the
whole session. The `system` fixture starts the services anew for each test and deletes all
their data afterwards.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from argon2 import PasswordHasher, profiles
from sqlalchemy import URL, make_url
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy, LogMessageWaitStrategy

from faults import ProviderFaults
from holdfast.bookings.core import rate_limits, security
from holdfast.bookings.domain import bookings
from holdfast.messaging import inbox, jobs, worker
from holdfast.payments import handlers
from system import (
    BROKER_DEFINITIONS,
    RABBITMQ_CONFIG,
    Booker,
    Infrastructure,
    Service,
    System,
    running,
)

SERVICES_FOLDER = Path(__file__).parents[2] / "services"
POSTGRES_ROLES = Path(__file__).parents[2] / "deploy" / "postgres" / "roles.sql"
# The images that Compose runs, digests included, so that the suite tests the same versions.
COMPOSE = (Path(__file__).parents[2] / "compose.yaml").read_text(encoding="utf-8")
[POSTGRES_IMAGE] = set(re.findall(r"image: (postgres:\S+)", COMPOSE))
[RABBITMQ_IMAGE] = set(re.findall(r"image: (rabbitmq:\S+)", COMPOSE))
[MAILPIT_IMAGE] = set(re.findall(r"image: (axllent/mailpit:\S+)", COMPOSE))
[REDIS_IMAGE] = set(re.findall(r"image: (redis:\S+)", COMPOSE))
RABBITMQ_PORT, SMTP_PORT, MAIL_API_PORT = 5672, 1025, 8025
QUICK = timedelta(seconds=0.05)
SHORT_HOLD = timedelta(seconds=1)
SHORT_PROVIDER_TIMEOUT = timedelta(seconds=0.5)


@pytest.fixture(scope="module")
def anyio_backend() -> tuple[str, dict[str, object]]:
    """The selector event loop, which the services use in their Linux containers.

    On Windows, asyncio's default proactor loop raises from socket.shutdown when it closes a
    connection that the peer has reset, and never detaches the connection from its server.
    FaultyLink's wait_closed() would then never return.
    """
    return "asyncio", {"loop_factory": asyncio.SelectorEventLoop}


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hash passwords with the cheapest Argon2 settings: the production ones are slow by design."""
    cheapest = PasswordHasher.from_parameters(profiles.CHEAPEST)
    monkeypatch.setattr(security, "_password_hasher", cheapest)


@pytest.fixture(autouse=True)
def generous_redis_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow Redis 5 seconds instead of 0.5.

    A first connection through Docker on a busy machine can exceed the production timeout, and
    logins would then be refused.
    """
    monkeypatch.setattr(rate_limits, "REDIS_TIMEOUT", timedelta(seconds=5))


@pytest.fixture(autouse=True)
def quick_loops(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten the waits of the workers' loops and the delay before a first retry.

    In production, the loops wait at least a second, and a first retry waits 30 seconds. The
    retry delay doubles after every failure here as well.
    """
    monkeypatch.setattr(worker, "POLL_INTERVAL", QUICK)
    monkeypatch.setattr(worker, "RECONNECT_DELAY", QUICK)
    monkeypatch.setattr(inbox, "STORE_RETRY_INTERVAL", QUICK)
    monkeypatch.setattr(jobs, "FIRST_RETRY_DELAY", QUICK)


@pytest.fixture
def short_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make holds expire after one second, for the tests that need an expiry.

    The default of ten minutes is longer than any test.
    """
    monkeypatch.setattr(bookings, "HOLD_DURATION", SHORT_HOLD)


@pytest.fixture
def short_provider_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make calls to the provider time out after half a second, for the tests of the slow card."""
    monkeypatch.setattr(handlers, "PROVIDER_TIMEOUT", SHORT_PROVIDER_TIMEOUT)


@pytest.fixture(scope="session")
def database_urls() -> Iterator[dict[Service, str]]:
    """The URL of each service's database for its app role, which can only read and write rows.

    One server holds the three databases. The owner role migrates each of them.
    """
    container = (
        PostgresContainer(POSTGRES_IMAGE, driver="asyncpg")
        .with_volume_mapping(POSTGRES_ROLES, "/roles.sql")
        .with_env("OWNER_PASSWORD", "owner")
        .with_env("APP_PASSWORD", "app")
    )
    with container as postgres:
        server = make_url(postgres.get_connection_url())
        for service in Service:
            _create_database(postgres, service)
            config = Config(toml_file=str(SERVICES_FOLDER / service / "pyproject.toml"))
            config.attributes["database_url"] = _as_role("owner", service, server)
            command.upgrade(config, "head")
        yield {service: _as_role("app", service, server) for service in Service}


def _as_role(role: str, service: Service, server: URL) -> str:
    """Return the database URL for a role, "owner" or "app", whose password is the same word."""
    url = server.set(database=service, username=f"{service}_{role}", password=role)
    return url.render_as_string(hide_password=False)


def _create_database(postgres: PostgresContainer, name: str) -> None:
    """Create a database and its roles, as the image's entrypoint does for its default database."""
    superuser = f"--username={postgres.username}"
    for client in (
        ["createdb", superuser, name],
        ["psql", superuser, f"--dbname={name}", "--set=ON_ERROR_STOP=1", "--file=/roles.sql"],
    ):
        exit_code, output = postgres.exec(client)
        assert exit_code == 0, output


@pytest.fixture(scope="session")
def rabbitmq() -> Iterator[DockerContainer]:
    """The broker with Compose's users, permissions and limits."""
    container = (
        DockerContainer(RABBITMQ_IMAGE)
        .with_volume_mapping(RABBITMQ_CONFIG / "definitions.json", BROKER_DEFINITIONS)
        .with_volume_mapping(
            RABBITMQ_CONFIG / "rabbitmq.conf", "/etc/rabbitmq/conf.d/20-holdfast.conf"
        )
        .with_exposed_ports(RABBITMQ_PORT)
        .waiting_for(LogMessageWaitStrategy("Server startup complete"))
    )
    with container:
        yield container


@pytest.fixture(scope="session")
def mailpit() -> Iterator[DockerContainer]:
    container = (
        DockerContainer(MAILPIT_IMAGE)
        .with_exposed_ports(SMTP_PORT, MAIL_API_PORT)
        .waiting_for(HttpWaitStrategy(MAIL_API_PORT, "/readyz"))
    )
    with container:
        yield container


@pytest.fixture(scope="session")
def redis() -> Iterator[RedisContainer]:
    with RedisContainer(REDIS_IMAGE) as container:
        yield container


@pytest.fixture(scope="session")
def infrastructure(
    database_urls: dict[Service, str],
    rabbitmq: DockerContainer,
    mailpit: DockerContainer,
    redis: RedisContainer,
) -> Infrastructure:
    mail_host = mailpit.get_container_host_ip()
    return Infrastructure(
        database_urls=database_urls,
        rabbitmq_host=rabbitmq.get_container_host_ip(),
        rabbitmq_port=int(rabbitmq.get_exposed_port(RABBITMQ_PORT)),
        smtp_host=mail_host,
        smtp_port=int(mailpit.get_exposed_port(SMTP_PORT)),
        mail_api_url=f"http://{mail_host}:{mailpit.get_exposed_port(MAIL_API_PORT)}",
        redis_url=f"redis://{redis.get_container_host_ip()}:{redis.get_exposed_port(redis.port)}/0",
    )


@pytest.fixture
def provider_faults(monkeypatch: pytest.MonkeyPatch) -> ProviderFaults:
    return ProviderFaults(monkeypatch)


@pytest.fixture
async def system(infrastructure: Infrastructure) -> AsyncIterator[System]:
    async with running(infrastructure) as system:
        yield system


@pytest.fixture
async def booker(system: System) -> Booker:
    return await system.sign_up_booker()
