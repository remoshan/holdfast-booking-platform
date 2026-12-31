"""Runs the booking service's worker: `python -m holdfast.bookings.worker`.

The worker runs the service's jobs, handles payment outcomes, publishes the outbox and purges ended
sign-ins daily. Any number of workers can run in parallel, but the connection limit of the
service's RabbitMQ user caps how many of them send and receive messages.
"""

import asyncio
from datetime import timedelta

from holdfast.bookings.core.config import WorkerSettings
from holdfast.bookings.services import auth, jobs, payments
from holdfast.messaging import worker as messaging_worker
from holdfast.messaging.worker import MessagingConfig
from holdfast.observability.logs import configure_logging
from holdfast.observability.tracing import configure_tracing

# The service's RabbitMQ queue, which stores payment outcomes while no worker is running.
QUEUE = "bookings"


async def run_worker(settings: WorkerSettings, stopping: asyncio.Event) -> None:
    await messaging_worker.run_worker(
        database_url=str(settings.database_url),
        jobs=jobs.HANDLERS,
        # No handler waits for anything but the database, so none leaves its transaction idle.
        longest_external_wait=timedelta(0),
        daily=[auth.purge_ended_sign_ins],
        messaging=MessagingConfig(
            str(settings.rabbitmq_url), queue=QUEUE, messages=payments.HANDLERS, publishes=True
        ),
        stopping=stopping,
    )


def main() -> None:
    configure_logging()
    configure_tracing()
    messaging_worker.main(lambda stopping: run_worker(WorkerSettings(), stopping))


if __name__ == "__main__":
    main()
