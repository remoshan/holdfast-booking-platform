"""Bookings, the rules every new booking must satisfy, what a booking costs, and how a booking
that costs something is held while it is paid for."""

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum, auto
from uuid import UUID

from holdfast.bookings.domain.errors import ConflictError, InvalidBookingError, TooManyBookingsError
from holdfast.bookings.domain.locations import Location
from holdfast.bookings.domain.periods import GRID_MINUTES, Period, is_on_grid

BOOKING_HORIZON_DAYS = 30
"""Bookings can start at most this many days after today, in the location's calendar."""
HOLD_DURATION = timedelta(minutes=10)
"""How long a booking that costs something holds its slot while the booker pays for it."""
MAX_UPCOMING_BOOKINGS = 30
"""How many active bookings that have not ended one member may hold in one organisation: about one
a day across the booking horizon, so that no one can claim most of its calendar in small pieces.
A booking may still fill a whole day's opening hours."""


class BookingStatus(StrEnum):
    HELD = auto()
    CONFIRMED = auto()
    CANCELLED = auto()
    EXPIRED = auto()


INACTIVE_STATUSES = frozenset({BookingStatus.CANCELLED, BookingStatus.EXPIRED})
"""Statuses whose bookings no longer hold their time. Every other status keeps the slot taken,
so a status added later blocks overlapping bookings until it is deliberately listed here and in
the database's exclusion constraint."""


class PaymentStatus(StrEnum):
    """Where a booking's payment stands. It can move on after the booking has stopped holding its
    time: a charge that lands after the hold ran out, or after a cancellation, is refunded."""

    CHARGING = auto()
    """The charge was asked for, and its outcome has not arrived."""
    PAID = auto()
    """Charged while the booking was held, which confirmed it."""
    DECLINED = auto()
    """The charge was declined: nothing was taken, and the booking was not made."""
    REFUNDING = auto()
    """Charged, but the charge pays for nothing, so its refund was asked for."""
    REFUNDED = auto()


_CHARGED = frozenset({PaymentStatus.PAID, PaymentStatus.REFUNDING, PaymentStatus.REFUNDED})
"""Payments whose charge went through."""


@dataclass(frozen=True, slots=True)
class Booking:
    id: UUID
    organisation_id: UUID
    resource_id: UUID
    user_id: UUID
    period: Period
    status: BookingStatus
    price: int
    """What the booking costs, in minor units of the organisation's currency."""
    hold_expires_at: datetime | None
    """When the hold on a booking that costs something runs out; None for a free booking."""
    created_at: datetime
    payment_status: PaymentStatus | None = None
    """None until someone pays for the booking, and always for a free one."""

    def pay(self, now: datetime) -> Booking:
        """Start paying for a held booking before its hold runs out. Paying again changes nothing,
        whatever has become of the payment since."""
        if self.payment_status is not None:
            return self
        if self.status is not BookingStatus.HELD:
            raise ConflictError(f"A booking that is {self.status} cannot be paid for.")
        if self._hold_has_run_out(now):
            raise ConflictError("The hold on this booking has run out.")
        return replace(self, payment_status=PaymentStatus.CHARGING)

    def charge_succeeded(self, now: datetime) -> Booking:
        """Settle a charge that went through. It confirms a booking that is still held; for one
        whose hold has run out, even if its expiry has not run yet, or that was cancelled, it pays
        for nothing and is to be refunded. A copy of an outcome already settled changes nothing."""
        if self.payment_status in _CHARGED:
            return self
        self._require_payment(PaymentStatus.CHARGING, "be charged")
        if self.status is BookingStatus.HELD and not self._hold_has_run_out(now):
            return replace(self, status=BookingStatus.CONFIRMED, payment_status=PaymentStatus.PAID)
        status = BookingStatus.EXPIRED if self.status is BookingStatus.HELD else self.status
        return replace(self, status=status, payment_status=PaymentStatus.REFUNDING)

    def charge_declined(self, now: datetime) -> Booking:
        """Settle a charge that was declined. A booking that is still held is cancelled, or expired
        if its hold has run out, so that its fate never depends on whether the outcome or the
        expiry ran first. A booking already cancelled or expired keeps its status."""
        if self.payment_status is PaymentStatus.DECLINED:
            return self
        self._require_payment(PaymentStatus.CHARGING, "be declined")
        status = self.status
        if status is BookingStatus.HELD:
            hold_ran_out = self._hold_has_run_out(now)
            status = BookingStatus.EXPIRED if hold_ran_out else BookingStatus.CANCELLED
        return replace(self, status=status, payment_status=PaymentStatus.DECLINED)

    def charge_refunded(self) -> Booking:
        """Settle a refund. A copy of it changes nothing."""
        if self.payment_status is PaymentStatus.REFUNDED:
            return self
        self._require_payment(PaymentStatus.REFUNDING, "be refunded")
        return replace(self, payment_status=PaymentStatus.REFUNDED)

    def expire(self, now: datetime) -> Booking:
        """Release a held booking whose hold has run out. A booking that was confirmed or
        cancelled in the meantime stays as it is."""
        if self.status is not BookingStatus.HELD:
            return self
        if not self._hold_has_run_out(now):
            raise ConflictError("The hold on this booking has not run out yet.")
        return replace(self, status=BookingStatus.EXPIRED)

    def cancel(self, now: datetime) -> Booking:
        """Cancel a booking that has not started yet. A paid booking's charge is to be refunded;
        a charge still in flight is settled when its outcome arrives. Cancelling a booking that is
        already cancelled or expired changes nothing."""
        if self.status in INACTIVE_STATUSES:
            return self
        if self.period.start <= now:
            raise ConflictError("A booking that has already started cannot be cancelled.")
        payment_status = self.payment_status
        if payment_status is PaymentStatus.PAID:
            payment_status = PaymentStatus.REFUNDING
        return replace(self, status=BookingStatus.CANCELLED, payment_status=payment_status)

    def _hold_has_run_out(self, now: datetime) -> bool:
        return self.hold_expires_at is not None and self.hold_expires_at <= now

    def _require_payment(self, expected: PaymentStatus, outcome: str) -> None:
        """Raise unless the payment stands where an outcome can settle it. Only a bug sends one
        that cannot, so the job that handles it fails, as an alarm."""
        if self.payment_status is not expected:
            raise ConflictError(
                f"A booking whose payment is {self.payment_status or 'not asked for'} cannot"
                f" {outcome}."
            )


def hold_expiry(price: int, now: datetime) -> datetime | None:
    """When a new booking's hold runs out. A booking that costs something is held while it is
    paid for; a free booking is confirmed at once and needs no hold (None)."""
    return now + HOLD_DURATION if price > 0 else None


def last_bookable_day(location: Location, now: datetime) -> date:
    return now.astimezone(location.timezone).date() + timedelta(days=BOOKING_HORIZON_DAYS)


def check_booking_cap(upcoming: int) -> None:
    """Raise TooManyBookingsError if a member who already holds `upcoming` active bookings that
    have not ended, in one organisation, may not book another there."""
    if upcoming >= MAX_UPCOMING_BOOKINGS:
        raise TooManyBookingsError(
            f"You have {upcoming} upcoming bookings here, and anyone may have at most"
            f" {MAX_UPCOMING_BOOKINGS}. Cancel one, or book again once one has ended."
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
    """The price of a period at an hourly rate, rounded half up to a whole minor unit.

    The duration is elapsed time, so a booking that spans a daylight-saving change is charged
    for the hours that actually pass, not the hours on the clock.
    """
    minutes = period.duration // timedelta(minutes=1)
    return (hourly_price * minutes + 30) // 60
