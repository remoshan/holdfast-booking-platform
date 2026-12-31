"""Booking rules, prices, and the state transitions of a booking and its payment."""

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum, auto
from uuid import UUID

from holdfast.bookings.domain.errors import ConflictError, InvalidBookingError, TooManyBookingsError
from holdfast.bookings.domain.locations import Location
from holdfast.bookings.domain.periods import GRID_MINUTES, Period, is_on_grid

# A booking can start at most this many days after today, in the location's time zone.
BOOKING_HORIZON_DAYS = 30
# How long a booking with a price keeps its slot while it waits for payment.
HOLD_DURATION = timedelta(minutes=10)
# Per member and organisation, counting active bookings that have not ended. About one per day
# of the booking horizon, so that one member cannot block most of the calendar with short
# bookings. A single booking may fill a whole day's opening hours.
MAX_UPCOMING_BOOKINGS = 30


class BookingStatus(StrEnum):
    HELD = auto()
    CONFIRMED = auto()
    CANCELLED = auto()
    EXPIRED = auto()


# Statuses that free the booking's slot. Any other status blocks overlapping bookings, so a new
# status blocks them until it is added here and, by a migration, to the exclusion constraint.
INACTIVE_STATUSES = frozenset({BookingStatus.CANCELLED, BookingStatus.EXPIRED})


class PaymentStatus(StrEnum):
    """The state of a booking's payment.

    A charge that succeeds after the booking was cancelled or its hold expired is refunded.
    """

    # The charge was requested and has no outcome yet.
    CHARGING = auto()
    # The charge succeeded while the booking was held, which confirmed the booking.
    PAID = auto()
    # The charge was declined: nothing was charged and the booking is not confirmed.
    DECLINED = auto()
    # A refund was requested, because the booking was cancelled or its hold expired.
    REFUNDING = auto()
    REFUNDED = auto()


# States in which the charge has succeeded.
_CHARGED = frozenset({PaymentStatus.PAID, PaymentStatus.REFUNDING, PaymentStatus.REFUNDED})


@dataclass(frozen=True, slots=True)
class Booking:
    id: UUID
    organisation_id: UUID
    resource_id: UUID
    user_id: UUID
    period: Period
    status: BookingStatus
    # In minor units of the organisation's currency.
    price: int
    # None for a free booking, which is never held.
    hold_expires_at: datetime | None
    created_at: datetime
    # None until payment starts, and always for a free booking.
    payment_status: PaymentStatus | None = None

    def pay(self, now: datetime) -> Booking:
        """Start the payment of a held booking.

        Returns the booking unchanged if it already has a payment, even one that was declined
        or refunded. Raises ConflictError if the booking is not held or its hold has expired.
        """
        if self.payment_status is not None:
            return self
        if self.status is not BookingStatus.HELD:
            raise ConflictError(f"A booking that is {self.status} cannot be paid for.")
        if self._hold_has_expired(now):
            raise ConflictError("The hold on this booking has expired.")
        return replace(self, payment_status=PaymentStatus.CHARGING)

    def charge_succeeded(self, now: datetime) -> Booking:
        """Settle a successful charge.

        It confirms a booking that is held. If the hold has expired, even if the expiry job has
        not run, or if the booking was cancelled, the payment is marked for a refund instead. A
        duplicate outcome returns the booking unchanged.
        """
        if self.payment_status in _CHARGED:
            return self
        self._require_payment(PaymentStatus.CHARGING, "be charged")
        if self.status is BookingStatus.HELD and not self._hold_has_expired(now):
            return replace(self, status=BookingStatus.CONFIRMED, payment_status=PaymentStatus.PAID)
        status = BookingStatus.EXPIRED if self.status is BookingStatus.HELD else self.status
        return replace(self, status=status, payment_status=PaymentStatus.REFUNDING)

    def charge_declined(self, now: datetime) -> Booking:
        """Settle a declined charge.

        A held booking is cancelled, or expired if its hold has expired, so that the result does not
        depend on whether the outcome or the expiry job runs first. A booking that is already
        cancelled or expired keeps its status. A duplicate outcome returns the booking unchanged.
        """
        if self.payment_status is PaymentStatus.DECLINED:
            return self
        self._require_payment(PaymentStatus.CHARGING, "be declined")
        status = self.status
        if status is BookingStatus.HELD:
            hold_has_expired = self._hold_has_expired(now)
            status = BookingStatus.EXPIRED if hold_has_expired else BookingStatus.CANCELLED
        return replace(self, status=status, payment_status=PaymentStatus.DECLINED)

    def charge_refunded(self) -> Booking:
        """Settle a refund. A duplicate outcome returns the booking unchanged."""
        if self.payment_status is PaymentStatus.REFUNDED:
            return self
        self._require_payment(PaymentStatus.REFUNDING, "be refunded")
        return replace(self, payment_status=PaymentStatus.REFUNDED)

    def expire(self, now: datetime) -> Booking:
        """Release a held booking whose hold has expired.

        A booking that is not held is returned unchanged. Raises ConflictError if the hold has
        not expired yet.
        """
        if self.status is not BookingStatus.HELD:
            return self
        if not self._hold_has_expired(now):
            raise ConflictError("The hold on this booking has not expired yet.")
        return replace(self, status=BookingStatus.EXPIRED)

    def cancel(self, now: datetime) -> Booking:
        """Cancel a booking that has not started, or raise ConflictError if it has.

        A paid booking is marked for a refund. A charge in flight is settled when its outcome
        arrives. A booking that is already cancelled or expired is returned unchanged.
        """
        if self.status in INACTIVE_STATUSES:
            return self
        if self.period.start <= now:
            raise ConflictError("A booking that has already started cannot be cancelled.")
        payment_status = self.payment_status
        if payment_status is PaymentStatus.PAID:
            payment_status = PaymentStatus.REFUNDING
        return replace(self, status=BookingStatus.CANCELLED, payment_status=payment_status)

    def _hold_has_expired(self, now: datetime) -> bool:
        return self.hold_expires_at is not None and self.hold_expires_at <= now

    def _require_payment(self, expected: PaymentStatus, outcome: str) -> None:
        """Raise ConflictError unless the payment is in the state that the outcome settles.

        Only a bug can cause a mismatch, so the job that handles the outcome must fail rather
        than ignore it.
        """
        if self.payment_status is not expected:
            raise ConflictError(
                f"A booking whose payment is {self.payment_status or 'not requested'} cannot"
                f" {outcome}."
            )


def hold_expiry(price: int, now: datetime) -> datetime | None:
    """Return when a new booking's hold expires, or None for a free booking, which is not held."""
    return now + HOLD_DURATION if price > 0 else None


def last_bookable_day(location: Location, now: datetime) -> date:
    return now.astimezone(location.timezone).date() + timedelta(days=BOOKING_HORIZON_DAYS)


def check_booking_cap(upcoming: int) -> None:
    """Raise TooManyBookingsError if a member with `upcoming` bookings may not book another.

    `upcoming` counts the member's active bookings in the organisation that have not ended.
    """
    if upcoming >= MAX_UPCOMING_BOOKINGS:
        raise TooManyBookingsError(
            f"You already have {upcoming} upcoming bookings in this organisation; the limit is"
            f" {MAX_UPCOMING_BOOKINGS}. Cancel one, or wait until one has ended."
        )


def check_booking_rules(period: Period, location: Location, now: datetime) -> None:
    """Raise InvalidBookingError if a new booking for the period breaks a rule at the location."""
    local_start = period.start.astimezone(location.timezone)
    local_end = period.end.astimezone(location.timezone)
    if not (is_on_grid(local_start) and is_on_grid(local_end)):
        raise InvalidBookingError(
            f"Bookings must start and end on a {GRID_MINUTES}-minute boundary."
        )
    if period.start < now:
        raise InvalidBookingError("Bookings cannot start in the past.")
    if local_start.date() > last_bookable_day(location, now):
        raise InvalidBookingError(
            f"Bookings can start at most {BOOKING_HORIZON_DAYS} days from today."
        )
    opening_period = location.opening_period(local_start.date())
    if opening_period is None or not opening_period.contains(period):
        raise InvalidBookingError(
            "Bookings must fall within the location's opening hours on a single day."
        )


def price_for(period: Period, hourly_price: int) -> int:
    """Return the price of a period at an hourly price, rounded half up to a whole minor unit.

    The duration is elapsed time, so a booking across a daylight-saving change is charged for
    the hours that pass, not for the difference between the clock times.
    """
    minutes = period.duration // timedelta(minutes=1)
    return (hourly_price * minutes + 30) // 60
