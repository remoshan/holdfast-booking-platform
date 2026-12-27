"""The booking service's worker: runs the service's jobs, settles each payment from the outcomes the
payments service sends back, publishes the events and commands its changes leave in the outbox,
and cleans up ended sign-ins once a day, until stopped.

Run it with `python -m holdfast.bookings.worker`. Any number of workers can run side by side,
though only as many send and receive messages as the limits on the service's RabbitMQ user let
connect.
"""

import asyncio
from datetime import timedelta

from holdfast.bookings.core.config import WorkerSettings
from holdfast.bookings.services import auth, jobs, payments
from holdfast.messaging import worker as messaging_worker
from holdfast.messaging.worker import Messaging
from holdfast.observability.logs import configure_logging
from holdfast.observability.tracing import configure_tracing

QUEUE = "bookings"
"""The service's queue on RabbitMQ, which keeps the payments service's replies while it is down."""


async def run_worker(settings: WorkerSettings, stopping: asyncio.Event) -> None:
    await messaging_worker.run_worker(
        database_url=str(settings.database_url),
        jobs=jobs.HANDLERS,
        # The jobs, and the handlers of the payments service's replies, wait on nothing but the
        # database.
        longest_job=timedelta(0),
        daily=[auth.purge_ended_sign_ins],
        messaging=Messaging(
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
