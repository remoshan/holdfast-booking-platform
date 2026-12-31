from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest

from holdfast.bookings.domain.bookings import (
    HOLD_DURATION,
    Booking,
    BookingStatus,
    PaymentStatus,
    check_booking_cap,
    check_booking_rules,
    hold_expiry,
    price_for,
)
from holdfast.bookings.domain.errors import (
    ConflictError,
    InvalidBookingError,
    TooManyBookingsError,
)
from holdfast.bookings.domain.locations import Location
from holdfast.bookings.domain.periods import Period
from tests.support import LocalPeriod

MONDAY = date(2026, 11, 2)
TUESDAY = date(2026, 11, 3)
SUNDAY = date(2026, 11, 8)
NOW = datetime(2026, 11, 2, 7, 0, tzinfo=UTC)  # Monday 08:00 in Amsterdam
HOLD_EXPIRES_AT = NOW + HOLD_DURATION
JUST_BEFORE_EXPIRY = HOLD_EXPIRES_AT - timedelta(seconds=1)

HELD = BookingStatus.HELD
CONFIRMED = BookingStatus.CONFIRMED
CANCELLED = BookingStatus.CANCELLED
EXPIRED = BookingStatus.EXPIRED
CHARGING = PaymentStatus.CHARGING
PAID = PaymentStatus.PAID
DECLINED = PaymentStatus.DECLINED
REFUNDING = PaymentStatus.REFUNDING
REFUNDED = PaymentStatus.REFUNDED

# Each payment outcome, settled before the hold expires.
OUTCOMES: dict[str, Callable[[Booking], Booking]] = {
    "charge_succeeded": lambda booking: booking.charge_succeeded(JUST_BEFORE_EXPIRY),
    "charge_declined": lambda booking: booking.charge_declined(JUST_BEFORE_EXPIRY),
    "charge_refunded": lambda booking: booking.charge_refunded(),
}


def _booking(
    period: Period,
    status: BookingStatus = CONFIRMED,
    payment_status: PaymentStatus | None = None,
) -> Booking:
    """Return a booking made at NOW, with a price and therefore a hold that expires."""
    return Booking(
        id=uuid4(),
        organisation_id=uuid4(),
        resource_id=uuid4(),
        user_id=uuid4(),
        period=period,
        status=status,
        price=2000,
        hold_expires_at=HOLD_EXPIRES_AT,
        created_at=NOW,
        payment_status=payment_status,
    )


def test_a_booking_within_opening_hours_is_accepted(
    amsterdam_location: Location, local_period: LocalPeriod
) -> None:
    check_booking_rules(local_period(TUESDAY, "09:00", "10:30"), amsterdam_location, NOW)


def test_a_booking_on_the_last_day_of_the_horizon_is_accepted(
    amsterdam_location: Location, local_period: LocalPeriod
) -> None:
    check_booking_rules(
        local_period(MONDAY + timedelta(days=30), "09:00", "10:00"), amsterdam_location, NOW
    )


@pytest.mark.parametrize(
    ("day", "start", "end", "rule"),
    [
        (TUESDAY, "09:10", "10:00", "15-minute boundary"),
        (TUESDAY, "09:00", "10:10", "15-minute boundary"),
        (TUESDAY, "09:00:30", "10:00", "15-minute boundary"),
        (MONDAY - timedelta(days=7), "09:00", "10:00", "in the past"),
        (MONDAY + timedelta(days=31), "09:00", "10:00", "30 days"),
        (TUESDAY, "07:00", "09:00", "opening hours"),
        (TUESDAY, "17:00", "18:15", "opening hours"),
        (SUNDAY, "09:00", "10:00", "opening hours"),
    ],
)
def test_a_booking_that_breaks_a_rule_is_rejected(
    amsterdam_location: Location,
    local_period: LocalPeriod,
    day: date,
    start: str,
    end: str,
    rule: str,
) -> None:
    with pytest.raises(InvalidBookingError, match=rule):
        check_booking_rules(local_period(day, start, end), amsterdam_location, NOW)


@pytest.mark.parametrize(
    ("start", "end", "hourly_price", "expected"),
    [
        ("09:00", "10:00", 2000, 2000),
        ("09:00", "09:15", 2000, 500),
        ("09:00", "09:15", 1002, 251),  # 250.5 rounds half up
        ("09:00", "09:15", 1001, 250),  # 250.25 rounds down
        ("09:00", "17:00", 0, 0),
    ],
)
def test_price_is_the_hourly_rate_for_the_booked_time(
    local_period: LocalPeriod, start: str, end: str, hourly_price: int, expected: int
) -> None:
    assert price_for(local_period(TUESDAY, start, end), hourly_price) == expected


def test_price_counts_the_hours_that_pass_across_a_daylight_saving_change(
    local_period: LocalPeriod,
) -> None:
    # Clocks go back from 03:00 to 02:00 on 25 October 2026, so 00:00 to 04:00 lasts five hours.
    assert price_for(local_period(date(2026, 10, 25), "00:00", "04:00"), 1000) == 5000


def test_cancelling_twice_changes_nothing(local_period: LocalPeriod) -> None:
    cancelled = _booking(local_period(TUESDAY, "09:00", "10:00")).cancel(NOW)

    assert cancelled.cancel(NOW) == cancelled


def test_a_booking_that_has_started_cannot_be_cancelled(local_period: LocalPeriod) -> None:
    booking = _booking(local_period(MONDAY, "08:00", "09:00"))

    with pytest.raises(ConflictError, match="already started"):
        booking.cancel(NOW)


def test_a_booking_that_costs_something_is_held_for_ten_minutes() -> None:
    assert hold_expiry(price=1, now=NOW) == NOW + timedelta(minutes=10)


def test_a_free_booking_needs_no_hold() -> None:
    assert hold_expiry(price=0, now=NOW) is None


def test_paying_for_a_held_booking_starts_its_charge(local_period: LocalPeriod) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), HELD)

    paying = booking.pay(JUST_BEFORE_EXPIRY)

    assert (paying.status, paying.payment_status) == (HELD, CHARGING)


@pytest.mark.parametrize(
    ("status", "payment"),
    [(HELD, CHARGING), (CONFIRMED, PAID), (CANCELLED, DECLINED), (EXPIRED, REFUNDING)],
)
def test_paying_again_changes_nothing_in_any_payment_status(
    local_period: LocalPeriod, status: BookingStatus, payment: PaymentStatus
) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), status, payment)

    assert booking.pay(HOLD_EXPIRES_AT + timedelta(days=1)) is booking


def test_a_hold_that_has_run_out_cannot_be_paid_for(local_period: LocalPeriod) -> None:
    """The expiry time decides, even if the expiry job has not run yet."""
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), HELD)

    with pytest.raises(ConflictError, match="hold on this booking has expired"):
        booking.pay(HOLD_EXPIRES_AT)


@pytest.mark.parametrize("status", [CONFIRMED, CANCELLED, EXPIRED])
def test_only_a_held_booking_can_be_paid_for(
    local_period: LocalPeriod, status: BookingStatus
) -> None:
    """A confirmed booking without a payment is free, or was confirmed before payments existed."""
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), status)

    with pytest.raises(ConflictError, match=f"is {status} cannot be paid for"):
        booking.pay(NOW)


@pytest.mark.parametrize(
    ("before", "now", "after"),
    [
        ((HELD, CHARGING), JUST_BEFORE_EXPIRY, (CONFIRMED, PAID)),
        ((HELD, CHARGING), HOLD_EXPIRES_AT, (EXPIRED, REFUNDING)),
        ((EXPIRED, CHARGING), HOLD_EXPIRES_AT, (EXPIRED, REFUNDING)),
        ((CANCELLED, CHARGING), JUST_BEFORE_EXPIRY, (CANCELLED, REFUNDING)),
    ],
    ids=[
        "held: confirmed",
        "held past its hold, before the expiry ran: refunded instead",
        "expired: refunded",
        "cancelled: refunded",
    ],
)
def test_a_charge_that_succeeded_confirms_only_a_booking_whose_hold_lasts(
    local_period: LocalPeriod,
    before: tuple[BookingStatus, PaymentStatus],
    now: datetime,
    after: tuple[BookingStatus, PaymentStatus],
) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), *before)

    settled = booking.charge_succeeded(now)

    assert (settled.status, settled.payment_status) == after


@pytest.mark.parametrize(
    ("before", "now", "after"),
    [
        ((HELD, CHARGING), JUST_BEFORE_EXPIRY, (CANCELLED, DECLINED)),
        ((HELD, CHARGING), HOLD_EXPIRES_AT, (EXPIRED, DECLINED)),
        ((EXPIRED, CHARGING), HOLD_EXPIRES_AT, (EXPIRED, DECLINED)),
        ((CANCELLED, CHARGING), JUST_BEFORE_EXPIRY, (CANCELLED, DECLINED)),
    ],
    ids=[
        "held: cancelled",
        "held past its hold, before the expiry ran: expired, as the expiry would have",
        "expired: stays expired",
        "cancelled: stays cancelled",
    ],
)
def test_a_charge_that_was_declined_releases_the_booking(
    local_period: LocalPeriod,
    before: tuple[BookingStatus, PaymentStatus],
    now: datetime,
    after: tuple[BookingStatus, PaymentStatus],
) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), *before)

    settled = booking.charge_declined(now)

    assert (settled.status, settled.payment_status) == after


@pytest.mark.parametrize("status", [CANCELLED, EXPIRED])
def test_a_refund_settles_the_payment_and_leaves_the_status(
    local_period: LocalPeriod, status: BookingStatus
) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), status, REFUNDING)

    settled = booking.charge_refunded()

    assert (settled.status, settled.payment_status) == (status, REFUNDED)


@pytest.mark.parametrize(
    ("status", "payment", "outcome"),
    [
        (CONFIRMED, PAID, "charge_succeeded"),
        (CANCELLED, REFUNDING, "charge_succeeded"),
        (EXPIRED, REFUNDED, "charge_succeeded"),
        (CANCELLED, DECLINED, "charge_declined"),
        (EXPIRED, REFUNDED, "charge_refunded"),
    ],
)
def test_a_duplicate_of_a_settled_outcome_changes_nothing(
    local_period: LocalPeriod, status: BookingStatus, payment: PaymentStatus, outcome: str
) -> None:
    """The same object is returned, which is how the callers recognise a duplicate."""
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), status, payment)

    assert OUTCOMES[outcome](booking) is booking


@pytest.mark.parametrize(
    ("status", "payment", "outcome", "refusal"),
    [
        (HELD, None, "charge_succeeded", "not requested cannot be charged"),
        (CANCELLED, DECLINED, "charge_succeeded", "declined cannot be charged"),
        (HELD, None, "charge_declined", "not requested cannot be declined"),
        (CONFIRMED, PAID, "charge_declined", "paid cannot be declined"),
        (CANCELLED, REFUNDING, "charge_declined", "refunding cannot be declined"),
        (HELD, CHARGING, "charge_refunded", "charging cannot be refunded"),
        (CONFIRMED, PAID, "charge_refunded", "paid cannot be refunded"),
        (CANCELLED, DECLINED, "charge_refunded", "declined cannot be refunded"),
    ],
)
def test_an_impossible_outcome_is_refused(
    local_period: LocalPeriod,
    status: BookingStatus,
    payment: PaymentStatus | None,
    outcome: str,
    refusal: str,
) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), status, payment)

    with pytest.raises(ConflictError, match=refusal):
        OUTCOMES[outcome](booking)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ((CONFIRMED, PAID), (CANCELLED, REFUNDING)),
        ((HELD, CHARGING), (CANCELLED, CHARGING)),
        ((CONFIRMED, None), (CANCELLED, None)),
    ],
    ids=["paid: refunded", "charging: settled by its outcome", "free: nothing to refund"],
)
def test_cancelling_refunds_a_paid_booking(
    local_period: LocalPeriod,
    before: tuple[BookingStatus, PaymentStatus | None],
    after: tuple[BookingStatus, PaymentStatus | None],
) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), *before)

    cancelled = booking.cancel(NOW)

    assert (cancelled.status, cancelled.payment_status) == after


def test_a_hold_that_runs_out_mid_charge_expires_and_keeps_its_charge_in_flight(
    local_period: LocalPeriod,
) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), HELD, CHARGING)

    expired = booking.expire(HOLD_EXPIRES_AT)

    assert (expired.status, expired.payment_status) == (EXPIRED, CHARGING)


def test_a_hold_that_has_run_out_expires(local_period: LocalPeriod) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), HELD)

    assert booking.expire(HOLD_EXPIRES_AT).status is EXPIRED


def test_a_hold_cannot_expire_before_it_runs_out(local_period: LocalPeriod) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), HELD)

    with pytest.raises(ConflictError, match="not expired yet"):
        booking.expire(JUST_BEFORE_EXPIRY)


@pytest.mark.parametrize("status", [CONFIRMED, CANCELLED])
def test_a_booking_confirmed_or_cancelled_before_its_hold_ran_out_does_not_expire(
    local_period: LocalPeriod, status: BookingStatus
) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), status)

    assert booking.expire(HOLD_EXPIRES_AT) == booking


def test_a_held_booking_can_be_cancelled(local_period: LocalPeriod) -> None:
    booking = _booking(local_period(TUESDAY, "09:00", "10:00"), HELD)

    assert booking.cancel(NOW).status is CANCELLED


def test_cancelling_an_expired_booking_changes_nothing(local_period: LocalPeriod) -> None:
    expired = _booking(local_period(TUESDAY, "09:00", "10:00"), EXPIRED)

    assert expired.cancel(NOW) == expired


def test_a_member_may_have_thirty_upcoming_bookings_in_an_organisation() -> None:
    """The numbers are written out, so that changing the cap fails the test."""
    check_booking_cap(29)

    with pytest.raises(TooManyBookingsError):
        check_booking_cap(30)
