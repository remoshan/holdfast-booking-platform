"""Persistence for bookings. Every query is scoped to one organisation, resource or user."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, Function, exists, func, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import Range, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from holdfast.bookings.domain.bookings import INACTIVE_STATUSES, Booking, BookingStatus
from holdfast.bookings.domain.errors import BookingConflictError, NotFoundError
from holdfast.bookings.domain.pagination import Page
from holdfast.bookings.domain.periods import Period
from holdfast.bookings.repositories.pagination import fetch_page, fetch_sorted_page
from holdfast.bookings.repositories.records import BookingRecord, MembershipRecord


async def add(
    session: AsyncSession,
    organisation_id: UUID,
    resource_id: UUID,
    user_id: UUID,
    period: Period,
    price: int,
    hold_expires_at: datetime | None = None,
    idempotency_key: str | None = None,
) -> Booking:
    """Insert a booking: held until `hold_expires_at` if that is given, confirmed otherwise.

    Raises BookingConflictError if it overlaps an active booking of the resource, or if the
    user already used the idempotency key; the caller distinguishes the two. Database constraints
    decide both, so at most one of several conflicting requests succeeds.
    """
    record = await session.scalar(
        insert(BookingRecord)
        .values(
            organisation_id=organisation_id,
            resource_id=resource_id,
            user_id=user_id,
            period=_to_range(period),
            status=BookingStatus.CONFIRMED if hold_expires_at is None else BookingStatus.HELD,
            price=price,
            hold_expires_at=hold_expires_at,
            idempotency_key=idempotency_key,
        )
        # A plain INSERT would make conflicting transactions wait for each other, and Postgres
        # would abort some of them as deadlocks. No constraint is named, so that this covers
        # both the exclusion constraint and the unique index on idempotency keys.
        .on_conflict_do_nothing()
        .returning(BookingRecord)
    )
    if record is None:
        raise BookingConflictError("The resource is already booked for part of this period.")
    return _to_booking(record)


async def get(
    session: AsyncSession, organisation_id: UUID, booking_id: UUID, *, for_update: bool = False
) -> Booking:
    """Return the booking, or raise NotFoundError.

    With `for_update`, the row is locked until the transaction ends. A caller that changes the
    status must lock the row, so that a concurrent change waits and then sees the new status.
    """
    query = select(BookingRecord).where(
        BookingRecord.organisation_id == organisation_id, BookingRecord.id == booking_id
    )
    record = await session.scalar(query.with_for_update() if for_update else query)
    if record is None:
        raise NotFoundError("Booking", booking_id)
    return _to_booking(record)


async def find_by_idempotency_key(
    session: AsyncSession, user_id: UUID, idempotency_key: str
) -> Booking | None:
    record = await session.scalar(
        select(BookingRecord).where(
            BookingRecord.user_id == user_id, BookingRecord.idempotency_key == idempotency_key
        )
    )
    return None if record is None else _to_booking(record)


async def list_page(
    session: AsyncSession,
    organisation_id: UUID,
    resource_id: UUID,
    booked_by: UUID | None,
    after: UUID | None,
    limit: int,
) -> Page[Booking]:
    """Return a page of the resource's bookings, only those of `booked_by` if it is given."""
    query = select(BookingRecord).where(
        BookingRecord.organisation_id == organisation_id,
        BookingRecord.resource_id == resource_id,
    )
    if booked_by is not None:
        query = query.where(BookingRecord.user_id == booked_by)
    return await fetch_page(session, query, BookingRecord.id, after, limit, _to_booking)


async def list_upcoming(
    session: AsyncSession, user_id: UUID, now: datetime, after: UUID | None, limit: int
) -> Page[Booking]:
    """Return a page of the user's active bookings that have not ended, sorted by start, then id.

    Only organisations that the user belongs to are included. The cursor is the id of the
    previous page's last booking, whose start is looked up to continue after it.
    """
    start = _start_of(BookingRecord.period)
    query = select(BookingRecord).where(
        BookingRecord.user_id == user_id,
        BookingRecord.status.not_in(INACTIVE_STATUSES),
        _end_of(BookingRecord.period) > now,
        exists().where(
            MembershipRecord.organisation_id == BookingRecord.organisation_id,
            MembershipRecord.user_id == user_id,
        ),
    )
    if after is not None:
        previous = aliased(BookingRecord)
        previous_start = (
            select(_start_of(previous.period))
            .where(previous.id == after, previous.user_id == user_id)
            .scalar_subquery()
        )
        query = query.where(tuple_(start, BookingRecord.id) > tuple_(previous_start, after))
    sorted_query = query.order_by(start, BookingRecord.id)
    return await fetch_sorted_page(session, sorted_query, BookingRecord.id, limit, _to_booking)


async def lock_member_bookings(session: AsyncSession, organisation_id: UUID, user_id: UUID) -> None:
    """Serialise the member's bookings in the organisation until the transaction ends.

    The caller can then count the upcoming bookings and add one without a race. An advisory
    lock is used, because a lock on the membership row would also block changing the member's
    role or removing them while a booking is in progress.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:member, 0))"),
        {"member": f"bookings of {user_id} in {organisation_id}"},
    )


async def count_upcoming(
    session: AsyncSession, organisation_id: UUID, user_id: UUID, now: datetime
) -> int:
    """Count the user's active bookings in the organisation that have not ended by `now`."""
    count = await session.execute(
        select(func.count()).where(
            BookingRecord.user_id == user_id,
            BookingRecord.organisation_id == organisation_id,
            BookingRecord.status.not_in(INACTIVE_STATUSES),
            _end_of(BookingRecord.period) > now,
        )
    )
    return count.scalar_one()


async def list_active_periods(
    session: AsyncSession, resource_id: UUID, window: Period
) -> list[Period]:
    """Return the periods of the resource's active bookings that overlap the window."""
    ranges = await session.scalars(
        select(BookingRecord.period).where(
            BookingRecord.resource_id == resource_id,
            BookingRecord.status.not_in(INACTIVE_STATUSES),
            BookingRecord.period.overlaps(_to_range(window)),
        )
    )
    return [_to_period(booked) for booked in ranges]


async def save(session: AsyncSession, booking: Booking) -> None:
    """Store the booking's status and payment status, the only fields its transitions change."""
    await session.execute(
        update(BookingRecord)
        .where(
            BookingRecord.organisation_id == booking.organisation_id, BookingRecord.id == booking.id
        )
        .values(status=booking.status, payment_status=booking.payment_status)
    )


def _start_of(period: InstrumentedAttribute[Range[datetime]]) -> Function[datetime]:
    return func.lower(period, type_=DateTime(timezone=True))


def _end_of(period: InstrumentedAttribute[Range[datetime]]) -> Function[datetime]:
    return func.upper(period, type_=DateTime(timezone=True))


def _to_range(period: Period) -> Range[datetime]:
    return Range(period.start, period.end, bounds="[)")


def _to_period(booked: Range[datetime]) -> Period:
    if booked.lower is None or booked.upper is None:
        raise ValueError("Booking periods are always bounded.")
    return Period(booked.lower, booked.upper)


def _to_booking(record: BookingRecord) -> Booking:
    return Booking(
        id=record.id,
        organisation_id=record.organisation_id,
        resource_id=record.resource_id,
        user_id=record.user_id,
        period=_to_period(record.period),
        status=record.status,
        price=record.price,
        hold_expires_at=record.hold_expires_at,
        created_at=record.created_at,
        payment_status=record.payment_status,
    )
