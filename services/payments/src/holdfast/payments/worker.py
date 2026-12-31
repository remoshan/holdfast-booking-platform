"""Runs the payments service's worker: `python -m holdfast.payments.worker`.

The worker charges and refunds bookings on command, and publishes the outcomes. Any number of
workers can run in parallel, but the connection limit of the service's RabbitMQ user caps how
many of them send and receive messages.
"""

import asyncio
from datetime import timedelta

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from holdfast.messaging import worker as messaging_worker
from holdfast.messaging.worker import MessagingConfig
from holdfast.observability.logs import configure_logging
from holdfast.observability.tracing import configure_tracing
from holdfast.payments.config import WorkerSettings
from holdfast.payments.handlers import PROVIDER_TIMEOUT, build_handlers
from holdfast.payments.provider import Provider

# The service's RabbitMQ queue, which stores commands while no worker is running.
QUEUE = "payments"


async def run_worker(settings: WorkerSettings, stopping: asyncio.Event) -> None:
    # A separate engine, so that the provider's commits are independent of the jobs'
    # transactions.
    provider_engine = create_async_engine(str(settings.database_url), hide_parameters=True)
    provider = Provider(
        async_sessionmaker(provider_engine),
        delay=timedelta(seconds=settings.provider_delay_seconds),
        failure_rate=settings.provider_failure_rate,
    )
    try:
        await messaging_worker.run_worker(
            database_url=str(settings.database_url),
            jobs={},
            # No job waits for the provider longer than this.
            longest_external_wait=PROVIDER_TIMEOUT,
            daily=[],
            messaging=MessagingConfig(
                str(settings.rabbitmq_url),
                queue=QUEUE,
                messages=build_handlers(provider),
                publishes=True,
            ),
            stopping=stopping,
        )
    finally:
        await provider_engine.dispose()


def main() -> None:
    configure_logging()
    configure_tracing()
    messaging_worker.main(lambda stopping: run_worker(WorkerSettings(), stopping))


if __name__ == "__main__":
    main()
