"""The commands that the payments service receives and the outcomes that it sends back.

These models are this service's side of its contract with the booking service. A booking is
charged at most once, so its id identifies the charge in the ledger, at the provider and in
every outcome.
"""

from uuid import UUID

from pydantic import BaseModel, Field

CHARGE_BOOKING = "bookings.charge_booking"
REFUND_BOOKING = "bookings.refund_booking"
CHARGE_SUCCEEDED = "payments.charge_succeeded"
CHARGE_DECLINED = "payments.charge_declined"
CHARGE_REFUNDED = "payments.charge_refunded"


class ChargeBooking(BaseModel):
    # Only copied into the outcome: the ledger does not store it.
    organisation_id: UUID
    booking_id: UUID
    # The booking's price, in minor units of the currency.
    amount: int = Field(gt=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    # The card token that the payer received at checkout, e.g. pm_card_ok.
    payment_method: str = Field(min_length=1, max_length=255)


class RefundBooking(BaseModel):
    """Refund the booking's whole charge."""

    organisation_id: UUID
    booking_id: UUID


class Outcome(BaseModel):
    """The data that every payment outcome carries.

    The booking service looks the booking up within its organisation, so it needs both ids.
    """

    organisation_id: UUID
    booking_id: UUID
