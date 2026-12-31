"""Tests of the booking service's jobs and worker.

Most tests run one job directly, with the clock set to its due time. The job queue itself is
tested in the messaging library.
"""

import asyncio
from datetime import date, datetime, timedelta
from uuid import UUID

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient
from sqlalchemy import func, select

from holdfast.bookings import worker
from holdfast.bookings.core.config import WorkerSettings
from holdfast.bookings.domain.reminders import REMINDER_LEAD
from holdfast.bookings.repositories import bookings
from holdfast.bookings.repositories.records import RefreshTokenRecord
from holdfast.bookings.services import jobs
from holdfast.bookings.services.jobs import JobKind
from holdfast.messaging.jobs import run_next_job
from tests.support import (
    At,
    Book,
    Factory,
    Json,
    Pay,
    Published,
    Settle,
    StoredJobs,
    WaitForBlockedQueries,
)

pytestmark = pytest.mark.anyio


async def test_a_hold_that_runs_out_expires_and_frees_its_slot(
    app: FastAPI,
    client: AsyncClient,
    organisation: Json,
    resource: Json,
    book: Book,
    booking_day: date,
    at: At,
) -> None:
    held = (await book("09:00", "10:00")).json()

    ran = await run_next_job(
        app.state.sessions,
        jobs.HANDLERS,
        datetime.fromisoformat(held["hold_expires_at"]),
    )

    booking = await client.get(f"/organisations/{organisation['id']}/bookings/{held['id']}")
    availability = await client.get(
        f"/organisations/{organisation['id']}/resources/{resource['id']}/availability",
        params={"date": booking_day.isoformat()},
    )
    upcoming = await client.get("/users/me/bookings")
    assert ran
    assert booking.json()["status"] == "expired"
    assert [
        (datetime.fromisoformat(period["start"]), datetime.fromisoformat(period["end"]))
        for period in availability.json()["free"]
    ] == [(datetime.fromisoformat(at("08:00")), datetime.fromisoformat(at("18:00")))]
    assert upcoming.json()["items"] == []
    assert (await book("09:00", "10:00")).status_code == status.HTTP_201_CREATED


async def test_a_job_waits_until_it_is_due(
    app: FastAPI, client: AsyncClient, organisation: Json, book: Book
) -> None:
    held = (await book("09:00", "10:00")).json()
    just_before = datetime.fromisoformat(held["hold_expires_at"]) - timedelta(microseconds=1)

    ran = await run_next_job(app.state.sessions, jobs.HANDLERS, just_before)

    booking = await client.get(f"/organisations/{organisation['id']}/bookings/{held['id']}")
    assert not ran
    assert booking.json()["status"] == "held"


async def test_a_hold_paid_for_in_time_does_not_expire(
    app: FastAPI,
    client: AsyncClient,
    organisation: Json,
    book: Book,
    pay: Pay,
    settle: Settle,
    stored_jobs: StoredJobs,
) -> None:
    held = (await book("09:00", "10:00")).json()
    path = f"/organisations/{organisation['id']}/bookings/{held['id']}"
    await pay(held)
    await settle("charge_succeeded", held)

    await run_next_job(
        app.state.sessions,
        jobs.HANDLERS,
        datetime.fromisoformat(held["hold_expires_at"]),
    )

    assert (await client.get(path)).json()["status"] == "confirmed"
    assert [job.kind for job in await stored_jobs()] == [JobKind.SEND_REMINDER]


async def test_a_hold_paid_for_while_its_expiry_job_runs_stays_confirmed(
    app: FastAPI,
    client: AsyncClient,
    organisation: Json,
    book: Book,
    pay: Pay,
    stored_jobs: StoredJobs,
    wait_for_blocked_queries: WaitForBlockedQueries,
) -> None:
    """The payment outcome holds the row lock, so the expiry job waits and finds the booking paid.

    Without its own lock, the job would overwrite the confirmation with an expiry.
    """
    held = (await book("09:00", "10:00")).json()
    hold_expires_at = datetime.fromisoformat(held["hold_expires_at"])
    await pay(held)
    async with app.state.sessions() as settling, settling.begin():
        booking = await bookings.get(
            settling, UUID(organisation["id"]), UUID(held["id"]), for_update=True
        )
        expiring = asyncio.create_task(
            run_next_job(app.state.sessions, jobs.HANDLERS, hold_expires_at)
        )
        await wait_for_blocked_queries()
        just_in_time = hold_expires_at - timedelta(seconds=1)
        await bookings.save(settling, booking.charge_succeeded(just_in_time))
    ran = await expiring

    response = await client.get(f"/organisations/{organisation['id']}/bookings/{held['id']}")
    assert ran
    assert response.json()["status"] == "confirmed"
    assert await stored_jobs() == []


@pytest.mark.parametrize(
    ("action", "body", "status_code"),
    [("pay", {"payment_method": "pm_card_ok"}, 409), ("cancel", None, 200)],
)
async def test_paying_or_cancelling_while_a_hold_expires_waits_and_finds_it_expired(
    app: FastAPI,
    client: AsyncClient,
    organisation: Json,
    book: Book,
    wait_for_blocked_queries: WaitForBlockedQueries,
    action: str,
    body: Json | None,
    status_code: int,
) -> None:
    """The expiry holds the row lock, so the request waits and finds the booking expired.

    Without its own lock, a request that read the hold before the expiry committed would
    overwrite the expired booking after its slot was freed.
    """
    held = (await book("09:00", "10:00")).json()
    path = f"/organisations/{organisation['id']}/bookings/{held['id']}"
    async with app.state.sessions() as expiring, expiring.begin():
        booking = await bookings.get(
            expiring, UUID(organisation["id"]), UUID(held["id"]), for_update=True
        )
        hold_expires_at = datetime.fromisoformat(held["hold_expires_at"])
        await bookings.save(expiring, booking.expire(hold_expires_at))
        request = asyncio.create_task(client.post(f"{path}/{action}", json=body))
        await wait_for_blocked_queries()
    response = await request

    assert response.status_code == status_code
    assert (await client.get(path)).json()["status"] == "expired"


async def test_a_confirmed_booking_is_reminded_a_day_before_it_starts(
    app: FastAPI,
    book: Book,
    free_resource: Json,
    user: Json,
    stored_jobs: StoredJobs,
    published: Published,
) -> None:
    booking = (await book("09:00", "10:30", resource_id=free_resource["id"])).json()
    remind_at = datetime.fromisoformat(booking["start"]) - REMINDER_LEAD
    [reminder] = await stored_jobs()

    ran = await run_next_job(app.state.sessions, jobs.HANDLERS, remind_at)

    [reminder_due] = await _reminders_due(published)
    assert ran
    assert (reminder.kind, reminder.run_at) == (JobKind.SEND_REMINDER, remind_at)
    assert (reminder_due["booking_id"], reminder_due["recipient"]) == (booking["id"], user["email"])
    assert await stored_jobs() == []


async def test_a_cancelled_booking_gets_no_reminder(
    app: FastAPI,
    client: AsyncClient,
    organisation: Json,
    book: Book,
    free_resource: Json,
    stored_jobs: StoredJobs,
    published: Published,
) -> None:
    booking = (await book("09:00", "10:00", resource_id=free_resource["id"])).json()
    await client.post(f"/organisations/{organisation['id']}/bookings/{booking['id']}/cancel")

    ran = await run_next_job(
        app.state.sessions,
        jobs.HANDLERS,
        datetime.fromisoformat(booking["start"]) - REMINDER_LEAD,
    )

    assert ran
    assert await _reminders_due(published) == []
    assert await stored_jobs() == []


async def test_a_booker_who_has_left_the_organisation_gets_no_reminder(
    app: FastAPI,
    client: AsyncClient,
    organisation: Json,
    book: Book,
    free_resource: Json,
    add_member: Factory,
    stored_jobs: StoredJobs,
    published: Published,
) -> None:
    member = await add_member(organisation["id"], "member")
    booking = (
        await book("09:00", "10:00", headers=member["headers"], resource_id=free_resource["id"])
    ).json()
    await client.delete(f"/organisations/{organisation['id']}/members/{member['id']}")

    ran = await run_next_job(
        app.state.sessions,
        jobs.HANDLERS,
        datetime.fromisoformat(booking["start"]) - REMINDER_LEAD,
    )

    assert ran
    assert await _reminders_due(published) == []
    assert await stored_jobs() == []


async def test_the_worker_deletes_ended_sign_ins(
    app: FastAPI, anonymous_client: AsyncClient, user: Json, database_url: str
) -> None:
    """Daily tasks also run when the worker starts."""
    await anonymous_client.post("/auth/logout", json={"refresh_token": user["refresh_token"]})
    tokens_before = await _count_refresh_tokens(app)
    settings = WorkerSettings(
        database_url=database_url,
        # Nothing listens here: jobs and daily tasks do not need the broker.
        rabbitmq_url="amqp://bookings:bookings@127.0.0.1:1/",
    )

    stopping = asyncio.Event()
    running = asyncio.create_task(worker.run_worker(settings, stopping))
    try:
        async with asyncio.timeout(10):
            while True:
                if await _count_refresh_tokens(app) == 0:
                    break
                await asyncio.sleep(0.05)
    finally:
        stopping.set()
        await running

    assert tokens_before == 1


async def _reminders_due(published: Published) -> list[Json]:
    return [
        data for message_type, data in await published() if message_type == "bookings.reminder_due"
    ]


async def _count_refresh_tokens(app: FastAPI) -> int:
    async with app.state.sessions() as session:
        return await session.scalar(select(func.count()).select_from(RefreshTokenRecord)) or 0
