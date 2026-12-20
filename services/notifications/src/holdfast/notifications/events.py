"""The events the notifications service receives, as it reads them: the fields it needs from the
data of each. The booking service publishes them; what each must carry is this service's side of the
contract between the two, and fields it does not need are ignored."""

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
    recipient: str
    """The booker's email address."""
    resource_name: str
    location_name: str
    address: str
    timezone: str
    """The location's IANA time zone, on whose clock the email shows the times."""
    start: AwareDatetime
    end: AwareDatetime


class BookingConfirmed(BookingDetails):
    price: int
    """In minor units of the currency; 0 for a free booking."""
    currency: str


class BookingCancelled(BookingDetails):
    pass


class ReminderDue(BookingDetails):
    pass


class PaymentFailed(BookingDetails):
    """The booker's payment was declined, so the booking was not made and nothing was taken."""

    price: int
    """What the booking would have cost, in minor units of the currency."""
    currency: str


class RefundIssued(BookingDetails):
    amount: int
    """What was refunded, in minor units of the currency: the whole charge."""
    currency: str


class VerificationRequested(BaseModel):
    """A link that verifies an account's email address, to be emailed to it."""

    recipient: str
    link: str
    """Opening it verifies the address."""
    expires_at: AwareDatetime
