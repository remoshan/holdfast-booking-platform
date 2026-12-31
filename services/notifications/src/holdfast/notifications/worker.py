"""Runs the notifications service's worker: `python -m holdfast.notifications.worker`.

The worker sends emails for the booking service's events. Any number of workers can run in
parallel, but the connection limit of the service's RabbitMQ user caps how many of them receive
messages.
"""

import asyncio
from datetime import timedelta

from holdfast.messaging import worker as messaging_worker
from holdfast.messaging.worker import MessagingConfig
from holdfast.notifications.config import WorkerSettings
from holdfast.notifications.handlers import build_handlers
from holdfast.notifications.mailer import SEND_DEADLINE_SECONDS, Mailer
from holdfast.observability.logs import configure_logging
from holdfast.observability.tracing import configure_tracing

# The service's RabbitMQ queue, which stores events while no worker is running.
QUEUE = "notifications"


async def run_worker(settings: WorkerSettings, stopping: asyncio.Event) -> None:
    mailer = Mailer(settings.smtp_host, settings.smtp_port, settings.sender)
    await messaging_worker.run_worker(
        database_url=str(settings.database_url),
        jobs={},
        # A send is aborted at this deadline.
        longest_external_wait=timedelta(seconds=SEND_DEADLINE_SECONDS),
        daily=[],
        messaging=MessagingConfig(
            str(settings.rabbitmq_url),
            queue=QUEUE,
            messages=build_handlers(mailer),
            publishes=False,
        ),
        stopping=stopping,
    )


def main() -> None:
    configure_logging()
    configure_tracing()
    messaging_worker.main(lambda stopping: run_worker(WorkerSettings(), stopping))


if __name__ == "__main__":
    main()
