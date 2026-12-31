"""The events that the notifications service receives, with the fields that it needs.

The booking service publishes them. These models are the receiver's side of the contract
between the two services. Other fields are ignored.
"""

from uuid import UUID

from pydantic import AwareDatetime, BaseModel

BOOKING_CONFIRMED = "bookings.booking_confirmed"
BOOKING_CANCELLED = "bookings.booking_cancelled"
REMINDER_DUE = "bookings.reminder_due"
PAYMENT_FAILED = "bookings.payment_failed"
REFUND_ISSUED = "bookings.refund_issued"
VERIFICATION_REQUESTED = "bookings.verification_requested"


class BookingDetails(BaseModel):
    booking_id: UUID
    # The booker's email address.
    recipient: str
    resource_name: str
    location_name: str
    address: str
    # The location's IANA time zone, in which emails show the times.
    timezone: str
    start: AwareDatetime
    end: AwareDatetime


class BookingConfirmed(BookingDetails):
    # In minor units of the currency; 0 for a free booking.
    price: int
    currency: str


class BookingCancelled(BookingDetails):
    pass


class ReminderDue(BookingDetails):
    pass


class PaymentFailed(BookingDetails):
    """The payment was declined: the booking is not confirmed and nothing was charged."""

    # What the booking would have cost, in minor units of the currency.
    price: int
    currency: str


class RefundIssued(BookingDetails):
    # The whole charge, in minor units of the currency.
    amount: int
    currency: str


class VerificationRequested(BaseModel):
    """A request to email a verification link to an account's address."""

    recipient: str
    link: str
    expires_at: AwareDatetime
