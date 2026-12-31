import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import Connection, delete, select, text, update
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from holdfast.bookings.domain.bookings import INACTIVE_STATUSES, BookingStatus
from holdfast.bookings.domain.errors import BookingConflictError
from holdfast.bookings.domain.periods import Period
from holdfast.bookings.domain.reminders import REMINDER_LEAD
from holdfast.bookings.repositories import bookings
from holdfast.bookings.repositories.records import Base, BookingRecord
from holdfast.bookings.services.jobs import JobKind
from holdfast.messaging.inbox import UNREADABLE
from holdfast.messaging.jobs import enqueue
from holdfast.messaging.records import JobRecord, JobStatus
from tests.support import At, Book, Json, Pay, Settle, StoredJobs, WaitForBlockedQueries

pytestmark = pytest.mark.anyio


def _schema_differences(connection: Connection) -> list[object]:
    return list(compare_metadata(MigrationContext.configure(connection), Base.metadata))


async def test_migrations_match_records(database_url: str) -> None:
    """Fails if a record changes without a matching migration."""
    engine = create_async_engine(database_url)
    async with engine.connect() as connection:
        differences = await connection.run_sync(_schema_differences)
    await engine.dispose()

    assert differences == []


@pytest.mark.parametrize("status", list(BookingStatus))
async def test_only_inactive_bookings_leave_their_slot_free(
    app: FastAPI,
    organisation: Json,
    resource: Json,
    user: Json,
    at: At,
    status: BookingStatus,
) -> None:
    """Fails if a status becomes inactive without a migration that changes the constraint.

    Alembic does not compare exclusion constraints, so the test above cannot detect it.
    """
    organisation_id, resource_id, user_id = (
        UUID(entity["id"]) for entity in (organisation, resource, user)
    )
    period = Period(
        *(datetime.fromisoformat(at(clock)).astimezone(UTC) for clock in ("09:00", "10:00"))
    )
    async with app.state.sessions() as session, session.begin():
        session.add(
            BookingRecord(
                organisation_id=organisation_id,
                resource_id=resource_id,
                user_id=user_id,
                period=Range(period.start, period.end, bounds="[)"),
                status=status,
                price=0,
                hold_expires_at=period.start,
            )
        )

    async with app.state.sessions() as session, session.begin():
        try:
            await bookings.add(session, organisation_id, resource_id, user_id, period, price=0)
        except BookingConflictError:
            slot_free = False
        else:
            slot_free = True

    assert slot_free is (status in INACTIVE_STATUSES)


async def test_the_reminder_backfill_queues_what_confirming_would_have(
    app: FastAPI,
    alembic_config: Config,
    client: AsyncClient,
    organisation: Json,
    user: Json,
    book: Book,
    free_resource: Json,
    stored_jobs: StoredJobs,
) -> None:
    """Runs migration 0008 again over bookings whose reminder is missing or dead.

    Only a confirmed booking that starts more than a day ahead and has no reminder job, not
    even a dead one, gets one.
    """
    reminded = (await book("09:00", "10:00", resource_id=free_resource["id"])).json()
    forgotten = (await book("11:00", "12:00", resource_id=free_resource["id"])).json()
    cancelled = (await book("13:00", "14:00", resource_id=free_resource["id"])).json()
    await client.post(f"/organisations/{organisation['id']}/bookings/{cancelled['id']}/cancel")
    await book("15:00", "16:00")  # Held: it has a price and is not paid.
    expired = (await book("17:00", "18:00")).json()
    soon = datetime.now(UTC) + timedelta(hours=2)
    async with app.state.sessions() as session, session.begin():
        await bookings.add(
            session,
            UUID(organisation["id"]),
            UUID(free_resource["id"]),
            UUID(user["id"]),
            Period(soon, soon + timedelta(hours=1)),
            price=0,
        )
        await session.execute(
            update(BookingRecord)
            .where(BookingRecord.id == UUID(expired["id"]))
            .values(status=BookingStatus.EXPIRED)
        )
        # Simulates bookings confirmed before migration 0006, except the first, whose reminder
        # is a dead job.
        await session.execute(
            delete(JobRecord).where(
                JobRecord.kind == JobKind.SEND_REMINDER,
                ~JobRecord.payload.contains({"booking_id": reminded["id"]}),
            )
        )
        await session.execute(
            update(JobRecord)
            .where(JobRecord.payload.contains({"booking_id": reminded["id"]}))
            .values(status=JobStatus.DEAD)
        )

    await asyncio.to_thread(command.downgrade, alembic_config, "0007")
    await asyncio.to_thread(command.upgrade, alembic_config, "head")

    reminders = [job for job in await stored_jobs() if job.kind == JobKind.SEND_REMINDER]
    assert sorted(job.payload["booking_id"] for job in reminders) == sorted(
        [reminded["id"], forgotten["id"]]
    )
    [queued] = [job for job in reminders if job.payload["booking_id"] == forgotten["id"]]
    assert queued.payload == {"organisation_id": organisation["id"], "booking_id": forgotten["id"]}
    assert (queued.status, queued.attempts) == (JobStatus.QUEUED, 0)
    assert queued.run_at == datetime.fromisoformat(forgotten["start"]) - REMINDER_LEAD


async def test_undoing_the_holds_migration_cancels_unpaid_holds_and_keeps_the_rest(
    app: FastAPI,
    alembic_config: Config,
    book: Book,
    free_resource: Json,
) -> None:
    """Downgrading 0006 must cancel held and expired bookings before it rebuilds the constraint.

    The old constraint counts both as active, and here a held booking uses the slot that an
    expired one freed. The upgrade afterwards must accept the remaining bookings.
    """
    expired = (await book("09:00", "10:00")).json()
    async with app.state.sessions() as session, session.begin():
        await session.execute(
            update(BookingRecord)
            .where(BookingRecord.id == UUID(expired["id"]))
            .values(status=BookingStatus.EXPIRED)
        )
    held = (await book("09:00", "10:00")).json()
    confirmed = (await book("09:00", "10:00", resource_id=free_resource["id"])).json()

    await asyncio.to_thread(command.downgrade, alembic_config, "0005")
    async with app.state.sessions() as session:
        rows = await session.execute(text("SELECT id::text, status FROM bookings"))
        statuses: dict[str, str] = dict(rows.all())
    await asyncio.to_thread(command.upgrade, alembic_config, "head")

    assert statuses == {
        held["id"]: "cancelled",
        expired["id"]: "cancelled",
        confirmed["id"]: "confirmed",
    }


async def test_undoing_the_job_kinds_migration_keeps_only_the_booking_services_kinds(
    app: FastAPI,
    alembic_config: Config,
    stored_jobs: StoredJobs,
) -> None:
    """From 0009 the database accepts jobs of any kind, such as received or unreadable messages.

    The downgrade keeps only the jobs of the booking service's own two kinds, and restores the
    check that refuses all others. The upgrade removes the check again.
    """
    now = datetime.now(UTC)
    async with app.state.sessions() as session, session.begin():
        await enqueue(session, JobKind.EXPIRE_HOLD, {}, now)
        await enqueue(session, "payments.charge_succeeded", {}, now)
        session.add(
            JobRecord(
                kind=UNREADABLE,
                payload={"body": "?"},
                status=JobStatus.DEAD,
                attempts=1,
                run_at=now,
            )
        )

    await asyncio.to_thread(command.downgrade, alembic_config, "0008")
    # Selects only the kind: at this revision, the table lacks some of JobRecord's columns.
    async with app.state.sessions() as session:
        kinds_kept = list(await session.scalars(select(JobRecord.kind)))
    with pytest.raises(IntegrityError):
        async with app.state.engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO jobs (kind, payload, status, attempts, run_at)"
                    " VALUES ('payments.charge_succeeded', '{}', 'queued', 0, now())"
                )
            )
    await asyncio.to_thread(command.upgrade, alembic_config, "head")
    async with app.state.sessions() as session, session.begin():
        await enqueue(session, "payments.charge_succeeded", {}, now)

    assert kinds_kept == [JobKind.EXPIRE_HOLD]
    assert sorted(job.kind for job in await stored_jobs()) == [
        JobKind.EXPIRE_HOLD,
        "payments.charge_succeeded",
    ]


@pytest.mark.parametrize(
    ("revision_before", "leftovers", "rebuilt", "removed"),
    [
        pytest.param(
            "0004",
            [
                "CREATE INDEX ix_bookings_resource_id_id ON bookings (id)",
                "CREATE INDEX ix_memberships_user_id ON memberships (organisation_id)",
            ],
            {
                "ix_bookings_resource_id_id": "(resource_id, id)",
                "ix_memberships_user_id": "(user_id)",
            },
            [],
            id="0005",
        ),
        pytest.param(
            "0006",
            [
                "CREATE UNIQUE INDEX uq_bookings_user_id_idempotency_key ON bookings (id)",
                "CREATE INDEX ix_bookings_active_user_id_end_rebuilt ON bookings (id)",
            ],
            {
                "uq_bookings_user_id_idempotency_key": "WHERE (idempotency_key IS NOT NULL)",
                "ix_bookings_active_user_id_end": "'expired'",
            },
            ["ix_bookings_active_user_id_end_rebuilt"],
            id="0007",
        ),
        pytest.param(
            "0013",
            # The downgrade of 0014 keeps its columns, as a failed run would.
            ["CREATE UNIQUE INDEX uq_users_verification_token_hash ON users (id)"],
            {"uq_users_verification_token_hash": "WHERE (verification_token_hash IS NOT NULL)"},
            [],
            id="0014",
        ),
    ],
)
async def test_an_index_migration_recovers_when_run_again_after_failing_halfway(
    owner_url: str,
    alembic_config: Config,
    revision_before: str,
    leftovers: list[str],
    rebuilt: dict[str, str],
    removed: list[str],
) -> None:
    """A failed run can leave indexes behind, because concurrent builds cannot be rolled back.

    The leftovers here have the right names but wrong definitions, so the test fails if the
    migration keeps them.
    """
    await asyncio.to_thread(command.downgrade, alembic_config, revision_before)
    engine = create_async_engine(owner_url)
    try:
        async with engine.begin() as connection:
            for leftover in leftovers:
                await connection.execute(text(leftover))

        await asyncio.to_thread(command.upgrade, alembic_config, "head")

        async with engine.connect() as connection:
            rows = await connection.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes"
                    " WHERE tablename IN ('bookings', 'memberships', 'users')"
                )
            )
            indexes: dict[str, str] = dict(rows.all())
            differences = await connection.run_sync(_schema_differences)
    finally:
        await engine.dispose()
    for name, definition in rebuilt.items():
        assert definition in indexes[name]
    assert not set(removed) & set(indexes)
    assert differences == []


async def test_undoing_the_verification_migration_and_applying_it_again_keeps_verifications(
    app: FastAPI, alembic_config: Config, user: Json
) -> None:
    """Losing verifications would block every account from booking until it verified again."""
    await asyncio.to_thread(command.downgrade, alembic_config, "0013")
    await asyncio.to_thread(command.upgrade, alembic_config, "head")

    async with app.state.sessions() as session:
        verified_at = await session.scalar(
            text("SELECT email_verified_at FROM users WHERE id = :id"), {"id": UUID(user["id"])}
        )
    assert verified_at is not None


async def test_a_migration_outside_a_transaction_keeps_its_stamp_when_the_next_one_fails(
    owner_url: str,
    alembic_config: Config,
    book: Book,
    free_resource: Json,
) -> None:
    """Migration 0007 runs outside a transaction, so its revision stamp must be committed with it.

    If the stamp were committed with 0008, a failure of 0008 would leave the indexes of 0007 in
    a database stamped 0006.
    """
    await book("09:00", "10:00", resource_id=free_resource["id"])
    await asyncio.to_thread(command.downgrade, alembic_config, "0006")
    engine = create_async_engine(owner_url)
    try:
        async with engine.begin() as connection:
            # Migration 0008 queues the missing reminder, which this check refuses.
            await connection.execute(text("DELETE FROM jobs"))
            await connection.execute(
                text("ALTER TABLE jobs ADD CONSTRAINT refuses_every_job CHECK (false)")
            )

        with pytest.raises(IntegrityError):
            await asyncio.to_thread(command.upgrade, alembic_config, "head")

        async with engine.connect() as connection:
            revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
    finally:
        await engine.dispose()
    assert revision == "0007"


@pytest.mark.parametrize(
    ("money", "settled_by"), [("charge", "charge_declined"), ("refund", "charge_refunded")]
)
async def test_undoing_the_payment_migrations_is_refused_while_money_is_in_flight(
    app: FastAPI,
    alembic_config: Config,
    client: AsyncClient,
    organisation: Json,
    book: Book,
    pay: Pay,
    settle: Settle,
    money: str,
    settled_by: str,
) -> None:
    """Dropping the payment state while a charge or refund is in flight would lose track of it."""
    booking = (await book("09:00", "10:00")).json()
    await pay(booking)
    if money == "refund":
        await settle("charge_succeeded", booking)
        await client.post(f"/organisations/{organisation['id']}/bookings/{booking['id']}/cancel")

    with pytest.raises(RuntimeError, match=r"in flight: 1\. Run `alembic upgrade head`"):
        await asyncio.to_thread(command.downgrade, alembic_config, "0010")
    # The refused downgrade leaves the database at 0011, without the trace columns that the code
    # writes. The payment can be settled only after the upgrade that the error message asks for.
    await asyncio.to_thread(command.upgrade, alembic_config, "head")
    await settle(settled_by, booking)
    await asyncio.to_thread(command.downgrade, alembic_config, "0010")

    async with app.state.sessions() as session:
        columns = await session.scalars(
            text("SELECT column_name FROM information_schema.columns WHERE table_name = 'bookings'")
        )
        assert "payment_status" not in columns.all()


async def test_undoing_the_payment_migrations_counts_a_payment_made_while_it_waits(
    app: FastAPI,
    alembic_config: Config,
    organisation: Json,
    book: Book,
    wait_for_blocked_queries: WaitForBlockedQueries,
) -> None:
    """The downgrade locks the table before it counts the payments in flight.

    Otherwise a payment that a running API commits after the count would lose its state with
    the column, and its charge would never be settled.
    """
    held = (await book("09:00", "10:00")).json()
    async with app.state.sessions() as paying, paying.begin():
        booking = await bookings.get(
            paying, UUID(organisation["id"]), UUID(held["id"]), for_update=True
        )
        await bookings.save(paying, booking.pay(datetime.now(UTC)))
        undoing = asyncio.create_task(asyncio.to_thread(command.downgrade, alembic_config, "0010"))
        await wait_for_blocked_queries()

    with pytest.raises(RuntimeError, match="in flight: 1"):
        await undoing


async def test_the_payment_migrations_redo_over_bookings_in_every_status(
    app: FastAPI,
    alembic_config: Config,
    client: AsyncClient,
    organisation: Json,
    book: Book,
    pay: Pay,
    settle: Settle,
    free_resource: Json,
) -> None:
    """The downgrade and upgrade keep every status, and the checks accept every booking.

    A paid booking loses its payment status, and then looks like one confirmed before payments
    existed.
    """
    held = (await book("09:00", "10:00")).json()
    paid = (await book("10:00", "11:00")).json()
    await pay(paid)
    await settle("charge_succeeded", paid)
    cancelled = (await book("11:00", "12:00")).json()
    await client.post(f"/organisations/{organisation['id']}/bookings/{cancelled['id']}/cancel")
    expired = (await book("12:00", "13:00")).json()
    async with app.state.sessions() as session, session.begin():
        await session.execute(
            update(BookingRecord)
            .where(BookingRecord.id == UUID(expired["id"]))
            .values(status=BookingStatus.EXPIRED)
        )
    free = (await book("09:00", "10:00", resource_id=free_resource["id"])).json()

    await asyncio.to_thread(command.downgrade, alembic_config, "0010")
    await asyncio.to_thread(command.upgrade, alembic_config, "head")

    async with app.state.sessions() as session:
        rows = await session.execute(text("SELECT id::text, status, payment_status FROM bookings"))
        states = {booking_id: (state, payment) for booking_id, state, payment in rows.all()}
    assert states == {
        held["id"]: ("held", None),
        paid["id"]: ("confirmed", None),
        cancelled["id"]: ("cancelled", None),
        expired["id"]: ("expired", None),
        free["id"]: ("confirmed", None),
    }
