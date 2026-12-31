"""Fixtures for the messaging library's tests.

They provide a PostgreSQL database that is emptied after every test that uses `sessions`, a
RabbitMQ broker with a new queue for every test, and TCP proxies that can cut or stall the
connections to either.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import aio_pika
import pytest
from aio_pika import ExchangeType
from sqlalchemy import make_url, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from holdfast.messaging import inbox, worker
from holdfast.messaging.outbox import EXCHANGE
from holdfast.messaging.records import Base, JobRecord
from tests.support import SENDER, FaultyLink, Sessions, StoredJobs, declare_queue

# The images that Compose runs, digests included, so that the suite tests the same versions.
COMPOSE = (Path(__file__).parents[3] / "compose.yaml").read_text(encoding="utf-8")
[POSTGRES_IMAGE] = set(re.findall(r"image: (postgres:\S+)", COMPOSE))
[RABBITMQ_IMAGE] = set(re.findall(r"image: (rabbitmq:\S+)", COMPOSE))
RABBITMQ_PORT = 5672
EMPTY_ALL_TABLES = text(
    f"TRUNCATE {', '.join(table.name for table in Base.metadata.sorted_tables)}"
)


@pytest.fixture(autouse=True)
def quick_loops(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten the waits of the worker's loops, which are a second or more in production."""
    short = timedelta(seconds=0.05)
    monkeypatch.setattr(worker, "POLL_INTERVAL", short)
    monkeypatch.setattr(worker, "RECONNECT_DELAY", short)
    monkeypatch.setattr(inbox, "STORE_RETRY_INTERVAL", short)


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    with PostgresContainer(POSTGRES_IMAGE, driver="asyncpg") as postgres:
        url = postgres.get_connection_url()
        asyncio.run(_create_tables(url))
        yield url


async def _create_tables(database_url: str) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()


@pytest.fixture
async def sessions(database_url: str) -> AsyncIterator[Sessions]:
    engine = create_async_engine(database_url)
    yield async_sessionmaker(engine)
    async with engine.begin() as connection:
        await connection.execute(EMPTY_ALL_TABLES)
    await engine.dispose()


@pytest.fixture
def stored_jobs(sessions: Sessions) -> StoredJobs:
    """A function that returns every stored job, dead ones included, in order of due time."""

    async def stored_jobs() -> list[JobRecord]:
        async with sessions() as session:
            return list(await session.scalars(select(JobRecord).order_by(JobRecord.run_at)))

    return stored_jobs


@pytest.fixture(scope="session")
def rabbitmq() -> Iterator[DockerContainer]:
    """A broker whose only user is an administrator, with the exchange that the library looks up.

    In production, the broker declares the exchange from its definitions.
    """
    container = (
        DockerContainer(RABBITMQ_IMAGE)
        .with_env("RABBITMQ_DEFAULT_USER", SENDER)
        .with_env("RABBITMQ_DEFAULT_PASS", SENDER)
        .with_exposed_ports(RABBITMQ_PORT)
        .waiting_for(LogMessageWaitStrategy("Server startup complete"))
    )
    with container:
        asyncio.run(_declare_exchange(_url_of(container)))
        yield container


async def _declare_exchange(rabbitmq_url: str) -> None:
    async with await aio_pika.connect(rabbitmq_url) as connection:
        channel = await connection.channel()
        await channel.declare_exchange(EXCHANGE, ExchangeType.TOPIC, durable=True)


@pytest.fixture(scope="session")
def rabbitmq_url(rabbitmq: DockerContainer) -> str:
    return _url_of(rabbitmq)


def _url_of(rabbitmq: DockerContainer) -> str:
    host, port = rabbitmq.get_container_host_ip(), rabbitmq.get_exposed_port(RABBITMQ_PORT)
    return f"amqp://{SENDER}:{SENDER}@{host}:{port}/"


@pytest.fixture
async def queue(rabbitmq_url: str) -> AsyncIterator[str]:
    """A new queue, bound to test.ping and deleted after the test."""
    name = f"test-{uuid4()}"
    await declare_queue(rabbitmq_url, name, "test.ping")
    yield name
    async with await aio_pika.connect(rabbitmq_url) as connection:
        channel = await connection.channel()
        await channel.queue_delete(name)


@pytest.fixture
async def rabbitmq_link(rabbitmq: DockerContainer) -> AsyncIterator[FaultyLink]:
    host, port = rabbitmq.get_container_host_ip(), rabbitmq.get_exposed_port(RABBITMQ_PORT)
    async with FaultyLink(host, int(port)) as link:
        yield link


@pytest.fixture
def rabbitmq_link_url(rabbitmq_link: FaultyLink) -> str:
    """The broker's URL through its link.

    The 2-second heartbeat makes aiormq give up on a stalled connection after nine seconds.
    """
    return f"amqp://{SENDER}:{SENDER}@127.0.0.1:{rabbitmq_link.port}/?heartbeat=2"


@pytest.fixture
async def database_link(database_url: str) -> AsyncIterator[FaultyLink]:
    url = make_url(database_url)
    async with FaultyLink(url.host or "localhost", url.port or 5432) as link:
        yield link


@pytest.fixture
def database_link_url(database_url: str, database_link: FaultyLink) -> str:
    url = make_url(database_url).set(host="127.0.0.1", port=database_link.port)
    return url.render_as_string(hide_password=False)
