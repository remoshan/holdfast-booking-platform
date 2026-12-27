"""The payment saga on the booking service's side: what each outcome from the payments service does
to a booking, its slot, its reminder and what the booker hears, whatever raced it; and the refund a
cancellation asks for. Each outcome is stored as the worker's consumer stores it, and its job run as
the worker runs it, with the clock set as the test needs."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient, Response
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from holdfast.bookings.domain.bookings import BookingStatus
from holdfast.bookings.domain.periods import Period
from holdfast.bookings.repositories import bookings
from holdfast.bookings.repositories.records import BookingRecord
from holdfast.bookings.services import payments
from holdfast.bookings.services.jobs import JobKind
from holdfast.messaging.jobs import run_next_job
from holdfast.messaging.records import JobRecord

pytestmark = pytest.mark.anyio

type Json = dict[str, Any]
type Book = Callable[..., Awaitable[Response]]
type Pay = Callable[..., Awaitable[Response]]
type Settle = Callable[..., Awaitable[bool]]
type Receive = Callable[[str, Json, datetime], Awaitable[None]]
type Published = Callable[[], Awaitable[list[tuple[str, Json]]]]
type StoredJobs = Callable[[], Awaitable[list[JobRecord]]]
type Wait = Callable[[], Awaitable[None]]

A_SECOND = timedelta(seconds=1)


async def test_a_charge_that_succeeds_while_the_hold_lasts_confirms_the_booking(
    client: AsyncClient,
    book: Book,
    pay: Pay,
    settle: Settle,
    published: Published,
    stored_jobs: StoredJobs,
) -> None:
    held = (await book("09:00", "10:00")).json()
    await pay(held)

    ran = await settle("charge_succeeded", held)

    assert ran
    assert await _state(client, held) == ("confirmed", "paid")
    assert await _types(published) == ["bookings.charge_booking", "bookings.booking_confirmed"]
    assert sorted(job.kind for job in await stored_jobs()) == [
        JobKind.EXPIRE_HOLD,
        JobKind.SEND_REMINDER,
    ]


async def test_a_charge_that_is_declined_frees_the_slot_and_tells_the_booker(
    client: AsyncClient, book: Book, pay: Pay, settle: Settle, published: Published
) -> None:
    """With a Payment failed email, not a Booking cancelled one as well."""
    held = (await book("09:00", "10:00")).json()
    await pay(held, "pm_card_declined")

    await settle("charge_declined", held)

    [_, (message_type, data)] = await published()
    assert await _state(client, held) == ("cancelled", "declined")
    assert message_type == "bookings.payment_failed"
    assert (data["booking_id"], data["price"], data["currency"]) == (held["id"], 2000, "EUR")
    assert (await book("09:00", "10:00")).status_code == status.HTTP_201_CREATED


@pytest.mark.parametrize(
    "arrived",
    [A_SECOND, -A_SECOND],
    ids=["after the hold ran out", "before the hold ran out, its job running after"],
)
async def test_a_charge_that_lands_after_the_hold_ran_out_is_refunded(
    client: AsyncClient,
    book: Book,
    pay: Pay,
    settle: Settle,
    published: Published,
    stored_jobs: StoredJobs,
    arrived: timedelta,
) -> None:
    """The slot was freed on time, so the money goes back. An outcome that runs before the late
    expiry job expires the booking itself, as the expiry would have."""
    held = (await book("09:00", "10:00")).json()
    hold_expires_at = datetime.fromisoformat(held["hold_expires_at"])
    await pay(held)

    await settle(
        "charge_succeeded",
        held,
        now=hold_expires_at + A_SECOND,
        received_at=hold_expires_at + arrived,
    )
    refunding = await _state(client, held)
    await settle("charge_refunded", held, now=hold_expires_at + 2 * A_SECOND)

    assert refunding == ("expired", "refunding")
    assert await _state(client, held) == ("expired", "refunded")
    assert await _types(published) == [
        "bookings.charge_booking",
        "bookings.refund_booking",
        "bookings.refund_issued",
    ]
    assert await stored_jobs() == []


@pytest.mark.parametrize(
    "arrived",
    [A_SECOND, -A_SECOND],
    ids=["after the hold ran out", "before the hold ran out, its job running after"],
)
async def test_a_decline_that_lands_after_the_hold_ran_out_still_tells_the_booker(
    client: AsyncClient,
    book: Book,
    pay: Pay,
    settle: Settle,
    published: Published,
    arrived: timedelta,
) -> None:
    """Someone pressed Pay in time, and the booker is waiting for an answer. The booking ends
    expired either way, so its fate never depends on whether the outcome or the expiry ran first."""
    held = (await book("09:00", "10:00")).json()
    hold_expires_at = datetime.fromisoformat(held["hold_expires_at"])
    await pay(held)

    await settle(
        "charge_declined",
        held,
        now=hold_expires_at + A_SECOND,
        received_at=hold_expires_at + arrived,
    )

    assert await _state(client, held) == ("expired", "declined")
    assert await _types(published) == ["bookings.charge_booking", "bookings.payment_failed"]


async def test_a_charge_that_lands_after_a_cancellation_is_refunded(
    client: AsyncClient, book: Book, pay: Pay, settle: Settle, published: Published
) -> None:
    held = (await book("09:00", "10:00")).json()
    await pay(held)

    cancelled = await client.post(f"{_path(held)}/cancel")
    await settle("charge_succeeded", held)
    refunding = await _state(client, held)
    await settle("charge_refunded", held)

    assert (cancelled.json()["status"], cancelled.json()["payment_status"]) == (
        "cancelled",
        "charging",
    )
    assert refunding == ("cancelled", "refunding")
    assert await _state(client, held) == ("cancelled", "refunded")
    assert await _types(published) == [
        "bookings.charge_booking",
        "bookings.booking_cancelled",
        "bookings.refund_booking",
        "bookings.refund_issued",
    ]


async def test_a_decline_after_a_cancellation_tells_the_booker_nothing_more(
    client: AsyncClient, book: Book, pay: Pay, settle: Settle, published: Published
) -> None:
    """They were told of the cancellation, and nothing was taken."""
    held = (await book("09:00", "10:00")).json()
    await pay(held)
    await client.post(f"{_path(held)}/cancel")

    await settle("charge_declined", held)

    assert await _state(client, held) == ("cancelled", "declined")
    assert await _types(published) == ["bookings.charge_booking", "bookings.booking_cancelled"]


async def test_cancelling_a_paid_booking_refunds_it_in_full(
    client: AsyncClient,
    organisation: Json,
    book: Book,
    pay: Pay,
    settle: Settle,
    published: Published,
) -> None:
    held = (await book("09:00", "10:00")).json()
    await pay(held)
    await settle("charge_succeeded", held)

    cancelled = await client.post(f"{_path(held)}/cancel")
    again = await client.post(f"{_path(held)}/cancel")
    after_cancelling = await published()
    await settle("charge_refunded", held)

    [*_, (message_type, data)] = await published()
    assert (cancelled.json()["status"], cancelled.json()["payment_status"]) == (
        "cancelled",
        "refunding",
    )
    assert again.json() == cancelled.json()
    assert [message_type for message_type, _ in after_cancelling] == [
        "bookings.charge_booking",
        "bookings.booking_confirmed",
        "bookings.booking_cancelled",
        "bookings.refund_booking",
    ]
    assert after_cancelling[-1][1] == {
        "organisation_id": organisation["id"],
        "booking_id": held["id"],
    }
    assert await _state(client, held) == ("cancelled", "refunded")
    assert message_type == "bookings.refund_issued"
    assert (data["booking_id"], data["amount"], data["currency"]) == (held["id"], 2000, "EUR")


async def test_cancelling_a_booking_confirmed_before_payments_existed_refunds_nothing(
    app: FastAPI,
    client: AsyncClient,
    organisation: Json,
    resource: Json,
    user: Json,
    published: Published,
) -> None:
    """Confirmed through the stand-in for paying, it has a price but no payment: nothing was taken,
    so there is nothing to give back."""
    start = datetime.now(UTC) + timedelta(days=2)
    async with app.state.sessions() as session, session.begin():
        legacy = await bookings.add(
            session,
            UUID(organisation["id"]),
            UUID(resource["id"]),
            UUID(user["id"]),
            Period(start, start + timedelta(hours=1)),
            price=2000,
        )

    response = await client.post(f"/organisations/{organisation['id']}/bookings/{legacy.id}/cancel")

    assert (response.json()["status"], response.json()["payment_status"]) == ("cancelled", None)
    assert await _types(published) == ["bookings.booking_cancelled"]


@pytest.mark.parametrize("outcome", ["charge_succeeded", "charge_declined", "charge_refunded"])
async def test_a_copy_of_an_outcome_changes_nothing(
    client: AsyncClient,
    book: Book,
    pay: Pay,
    settle: Settle,
    published: Published,
    stored_jobs: StoredJobs,
    outcome: str,
) -> None:
    """A copy that comes as a new message gets past the inbox. The payment's state stops it, and
    its job succeeds rather than raising an alarm."""
    held = (await book("09:00", "10:00")).json()
    await pay(held)
    if outcome == "charge_refunded":
        await settle("charge_succeeded", held)
        await client.post(f"{_path(held)}/cancel")
    await settle(outcome, held)
    before = (await _state(client, held), await published(), await _job_ids(stored_jobs))

    ran = await settle(outcome, held)

    assert ran
    assert (await _state(client, held), await published(), await _job_ids(stored_jobs)) == before


async def test_an_outcome_only_a_bug_could_send_fails_its_job_and_changes_nothing(
    client: AsyncClient, book: Book, settle: Settle, published: Published, stored_jobs: StoredJobs
) -> None:
    """A refund of a booking nobody paid for: its job fails, and dies after its retries, as an
    alarm."""
    held = (await book("09:00", "10:00")).json()

    await settle("charge_refunded", held)

    [failed] = [job for job in await stored_jobs() if job.kind == payments.CHARGE_REFUNDED]
    assert failed.attempts == 1
    assert (failed.last_error or "").startswith("ConflictError")
    assert await _state(client, held) == ("held", None)
    assert await published() == []


async def test_a_booker_who_has_left_still_gets_their_refund_but_hears_nothing(
    client: AsyncClient,
    organisation: Json,
    book: Book,
    pay: Pay,
    settle: Settle,
    add_member: Callable[..., Awaitable[Json]],
    published: Published,
) -> None:
    """They can no longer see the booking and must not be sent its details, but the money is
    theirs."""
    member = await add_member(organisation["id"], "member")
    held = (await book("09:00", "10:00", headers=member["headers"])).json()
    await pay(held, headers=member["headers"])
    await settle("charge_succeeded", held)
    await client.delete(f"/organisations/{organisation['id']}/members/{member['id']}")
    told_as_a_member = await _types(published)

    await client.post(f"{_path(held)}/cancel")
    await settle("charge_refunded", held)

    assert told_as_a_member == ["bookings.charge_booking", "bookings.booking_confirmed"]
    assert await _types(published) == [*told_as_a_member, "bookings.refund_booking"]
    assert await _state(client, held) == ("cancelled", "refunded")


async def test_a_success_that_waits_on_a_cancellation_is_refunded(
    app: FastAPI,
    client: AsyncClient,
    organisation: Json,
    book: Book,
    pay: Pay,
    receive: Receive,
    published: Published,
    until_a_query_waits_for_a_lock: Wait,
) -> None:
    """Cancelling locks the booking's row, so the outcome waits for the cancellation to commit,
    then finds the booking cancelled. Without its own lock, it would confirm the booking over the
    cancellation."""
    held = (await book("09:00", "10:00")).json()
    await pay(held)
    now = datetime.now(UTC)
    await receive(payments.CHARGE_SUCCEEDED, _about(held), now)
    async with app.state.sessions() as cancelling, cancelling.begin():
        booking = await bookings.get(
            cancelling, UUID(organisation["id"]), UUID(held["id"]), for_update=True
        )
        settling = asyncio.create_task(run_next_job(app.state.sessions, payments.HANDLERS, now))
        await until_a_query_waits_for_a_lock()
        await bookings.save(cancelling, booking.cancel(now))
    await settling

    assert await _state(client, held) == ("cancelled", "refunding")
    assert await _types(published) == ["bookings.charge_booking", "bookings.refund_booking"]


async def test_a_decline_that_waits_on_an_expiry_ends_expired(
    app: FastAPI,
    client: AsyncClient,
    organisation: Json,
    book: Book,
    pay: Pay,
    receive: Receive,
    published: Published,
    until_a_query_waits_for_a_lock: Wait,
) -> None:
    """The expiry locks the booking's row, so the decline waits for it and finds the booking
    expired. The decline runs just before the hold ran out: without its own lock it would read
    the booking still held, and cancel it over the expiry."""
    held = (await book("09:00", "10:00")).json()
    hold_expires_at = datetime.fromisoformat(held["hold_expires_at"])
    await pay(held)
    await receive(payments.CHARGE_DECLINED, _about(held), hold_expires_at - A_SECOND)
    just_before = hold_expires_at - timedelta(microseconds=1)
    async with app.state.sessions() as expiring, expiring.begin():
        booking = await bookings.get(
            expiring, UUID(organisation["id"]), UUID(held["id"]), for_update=True
        )
        settling = asyncio.create_task(
            run_next_job(app.state.sessions, payments.HANDLERS, just_before)
        )
        await until_a_query_waits_for_a_lock()
        await bookings.save(expiring, booking.expire(hold_expires_at))
    await settling

    assert await _state(client, held) == ("expired", "declined")
    assert await _types(published) == ["bookings.charge_booking", "bookings.payment_failed"]


async def test_a_decline_that_waits_on_a_cancellation_tells_the_booker_nothing_more(
    app: FastAPI,
    client: AsyncClient,
    organisation: Json,
    book: Book,
    pay: Pay,
    receive: Receive,
    published: Published,
    until_a_query_waits_for_a_lock: Wait,
) -> None:
    """The cancellation was announced, so the decline, waiting on its lock, finds the booking
    cancelled and announces nothing. Without its own lock it would read the booking still held
    and announce a failed payment as well."""
    held = (await book("09:00", "10:00")).json()
    await pay(held)
    now = datetime.now(UTC)
    await receive(payments.CHARGE_DECLINED, _about(held), now)
    async with app.state.sessions() as cancelling, cancelling.begin():
        booking = await bookings.get(
            cancelling, UUID(organisation["id"]), UUID(held["id"]), for_update=True
        )
        settling = asyncio.create_task(run_next_job(app.state.sessions, payments.HANDLERS, now))
        await until_a_query_waits_for_a_lock()
        await bookings.save(cancelling, booking.cancel(now))
    await settling

    assert await _state(client, held) == ("cancelled", "declined")
    assert await _types(published) == ["bookings.charge_booking"]


@pytest.mark.parametrize(
    ("outcome", "status_written"),
    [(None, BookingStatus.CONFIRMED), ("charge_succeeded", BookingStatus.CANCELLED)],
    ids=["confirmed before its charge succeeded", "cancelled without its refund"],
)
async def test_the_database_refuses_a_booking_whose_status_and_payment_disagree(
    app: FastAPI,
    book: Book,
    pay: Pay,
    settle: Settle,
    outcome: str | None,
    status_written: BookingStatus,
) -> None:
    """Whatever wrote it, such as an old instance of the API during a deploy."""
    held = (await book("09:00", "10:00")).json()
    await pay(held)
    if outcome is not None:
        await settle(outcome, held)

    with pytest.raises(IntegrityError, match="ck_bookings_paid_exactly_when_confirmed"):
        await _write_status(app, held, status_written)


def _path(booking: Json) -> str:
    return f"/organisations/{booking['organisation_id']}/bookings/{booking['id']}"


def _about(booking: Json) -> Json:
    """What every outcome from the payments service carries."""
    return {"organisation_id": booking["organisation_id"], "booking_id": booking["id"]}


async def _state(client: AsyncClient, booking: Json) -> tuple[str, str | None]:
    current = (await client.get(_path(booking))).json()
    return current["status"], current["payment_status"]


async def _types(published: Published) -> list[str]:
    return [message_type for message_type, _ in await published()]


async def _job_ids(stored_jobs: StoredJobs) -> list[UUID]:
    return [job.id for job in await stored_jobs()]


async def _write_status(app: FastAPI, booking: Json, status_written: BookingStatus) -> None:
    async with app.state.sessions() as session, session.begin():
        await session.execute(
            update(BookingRecord)
            .where(BookingRecord.id == UUID(booking["id"]))
            .values(status=status_written)
        )
