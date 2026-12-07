"""Workers racing for jobs, and for the payments service's outcomes. A worker killed in the middle
of a job is tested with the notifications and payments services, whose jobs reach outside
systems."""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import Response
from sqlalchemy import select

from holdfast.bookings.domain.bookings import BookingStatus, PaymentStatus
from holdfast.bookings.domain.reminders import REMINDER_LEAD
from holdfast.bookings.repositories.records import BookingRecord
from holdfast.bookings.services import jobs, payments
from holdfast.messaging.jobs import run_next_job

pytestmark = pytest.mark.anyio

type Json = dict[str, Any]
type Book = Callable[..., Awaitable[Response]]
type Published = Callable[[], Awaitable[list[tuple[str, Json]]]]

RACING_WORKERS = 4


def _clock(minutes_after_opening: int) -> str:
    hours, minutes = divmod(8 * 60 + minutes_after_opening, 60)
    return f"{hours:02}:{minutes:02}"


async def test_racing_workers_run_each_job_exactly_once(
    app: FastAPI, book: Book, free_resource: Json, published: Published
) -> None:
    # Forty back-to-back 15-minute slots fill the opening hours: forty reminders to send.
    slots = [(_clock(offset), _clock(offset + 15)) for offset in range(0, 10 * 60, 15)]
    booked = [
        (await book(start, end, resource_id=free_resource["id"])).json() for start, end in slots
    ]
    # By then every reminder is due, and no booking has started.
    now = datetime.fromisoformat(booked[-1]["start"]) - REMINDER_LEAD

    async def work() -> int:
        jobs_run = 0
        while await run_next_job(app.state.sessions, jobs.HANDLERS, now):
            jobs_run += 1
        return jobs_run

    jobs_run = await asyncio.gather(*(work() for _ in range(RACING_WORKERS)))

    reminded = [
        data["booking_id"] for event, data in await published() if event == "bookings.reminder_due"
    ]
    assert sum(jobs_run) == len(booked)
    assert Counter(reminded) == Counter(booking["id"] for booking in booked)


async def test_racing_workers_settle_each_payment_once_as_its_hold_runs_out(
    app: FastAPI,
    book: Book,
    pay: Callable[..., Awaitable[Response]],
    receive: Callable[[str, Json, datetime], Awaitable[None]],
    published: Published,
) -> None:
    """Forty paid holds whose charges all succeed, while the workers run at the moment half of
    the holds run out. Each outcome falls due with its own booking's expiry, one just before and
    the next together, so that the two race on different workers. Each booking ends confirmed if
    its hold lasted, or else expired and refunded exactly once."""
    slots = [(_clock(offset), _clock(offset + 15)) for offset in range(0, 10 * 60, 15)]
    booked = [(await book(start, end)).json() for start, end in slots]
    for booking in booked:
        await pay(booking)
    now = datetime.fromisoformat(booked[len(booked) // 2]["hold_expires_at"])
    for index, booking in enumerate(booked):
        data = {"organisation_id": booking["organisation_id"], "booking_id": booking["id"]}
        hold_expires_at = datetime.fromisoformat(booking["hold_expires_at"])
        received_at = min(hold_expires_at - timedelta(microseconds=index % 2), now)
        await receive(payments.CHARGE_SUCCEEDED, data, received_at)

    async def work() -> None:
        while await run_next_job(app.state.sessions, jobs.HANDLERS | payments.HANDLERS, now):
            pass

    await asyncio.gather(*(work() for _ in range(RACING_WORKERS)))

    async with app.state.sessions() as session:
        rows = await session.execute(
            select(BookingRecord.id, BookingRecord.status, BookingRecord.payment_status)
        )
        states = {str(booking_id): (state, payment) for booking_id, state, payment in rows.all()}
    refunds = Counter(
        data["booking_id"]
        for event, data in await published()
        if event == "bookings.refund_booking"
    )
    outcomes: Counter[bool] = Counter()
    for booking in booked:
        lasted = datetime.fromisoformat(booking["hold_expires_at"]) > now
        expected = (
            (BookingStatus.CONFIRMED, PaymentStatus.PAID, 0)
            if lasted
            else (BookingStatus.EXPIRED, PaymentStatus.REFUNDING, 1)
        )
        assert (*states[booking["id"]], refunds[booking["id"]]) == expected
        outcomes[lasted] += 1
    # Half the holds lasted and half ran out, so both endings were raced.
    assert outcomes[True] > 0
    assert outcomes[False] > 0
