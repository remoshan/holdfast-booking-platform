"""The emails the notifications service sends: one for each kind of booking event, written for the
booker, with the booking's resource, place and times on the location's clock; and one with the
link that verifies an account's email address."""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from holdfast.notifications.events import (
    BookingCancelled,
    BookingConfirmed,
    BookingDetails,
    PaymentFailed,
    RefundIssued,
    ReminderDue,
    VerificationRequested,
)

# ISO 4217 currencies whose minor unit is not a hundredth of the major one. Prices travel as whole
# minor units, so showing one needs the number of digits after the decimal point.
_MINOR_UNIT_DIGITS = {
    **dict.fromkeys(
        (
            "BIF",
            "CLP",
            "DJF",
            "GNF",
            "ISK",
            "JPY",
            "KMF",
            "KRW",
            "PYG",
            "RWF",
            "UGX",
            "UYI",
            "VND",
            "VUV",
            "XAF",
            "XOF",
            "XPF",
        ),
        0,
    ),
    **dict.fromkeys(("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"), 3),
    **dict.fromkeys(("CLF", "UYW"), 4),
}


@dataclass(frozen=True, slots=True)
class Email:
    recipient: str
    subject: str
    body: str
    message_id: str
    """The same for every attempt to send it. A worker that stops after the mail server accepted
    the email sends it again, and mail clients that drop repeated message ids show it once."""


def booking_confirmed(event: BookingConfirmed) -> Email:
    paid = [f"Paid: {format_amount(event.price, event.currency)}"] if event.price else []
    return _email(event, "confirmed", "Booking confirmed", "Your booking is confirmed:", paid, "")


def booking_cancelled(event: BookingCancelled) -> Email:
    return _email(
        event, "cancelled", "Booking cancelled", "Your booking has been cancelled:", [], ""
    )


def reminder(event: ReminderDue) -> Email:
    return _email(
        event,
        "reminder",
        "Reminder",
        "This is a reminder of your booking:",
        [],
        "If you no longer need it, please cancel it so that someone else can book it.\n\n",
    )


def payment_failed(event: PaymentFailed) -> Email:
    return _email(
        event,
        "payment_failed",
        "Payment failed",
        "The payment was declined, so this booking was not made and nothing was charged:",
        [f"Price: {format_amount(event.price, event.currency)}"],
        "If you still want it, please book it again.\n\n",
    )


def refund_issued(event: RefundIssued) -> Email:
    return _email(
        event,
        "refund_issued",
        "Refund issued",
        "The payment for this booking has been refunded in full:",
        [f"Refunded: {format_amount(event.amount, event.currency)}"],
        "",
    )


def email_verification(event: VerificationRequested, message_key: str) -> Email:
    """The email with the link, named by the message that asked for it: the same for every
    attempt to send it, and new for every link."""
    expires_at = event.expires_at.astimezone(UTC)
    return Email(
        recipient=event.recipient,
        subject="Verify your email address",
        body=(
            "Hello,\n\n"
            "Open this link to verify your email address, so that you can book:\n\n"
            f"  {event.link}\n\n"
            f"It works until {expires_at:%A %d %B %Y, %H:%M} UTC. If you did not register "
            "with Holdfast, you can ignore this email.\n\n"
            "Holdfast\n"
        ),
        message_id=f"<email_verification.{message_key}@holdfast>",
    )


def format_amount(minor_units: int, currency: str) -> str:
    """An amount in a currency's major unit, with as many decimal places as its minor unit needs,
    such as 20.00 EUR or 2000 JPY."""
    digits = _MINOR_UNIT_DIGITS.get(currency, 2)
    return f"{Decimal(minor_units).scaleb(-digits):.{digits}f} {currency}"


def _email(
    event: BookingDetails,
    kind: str,
    heading: str,
    opening: str,
    extra_lines: list[str],
    closing: str,
) -> Email:
    timezone = ZoneInfo(event.timezone)
    start = event.start.astimezone(timezone)
    end = event.end.astimezone(timezone)
    # The API refuses line breaks in names now, but one stored before may hold some, and an email
    # header must stay on one line.
    resource_name = " ".join(event.resource_name.split())
    lines = [
        resource_name,
        f"{event.location_name}, {event.address}",
        f"{start:%A %d %B %Y}, {_clock(start)} to {_clock(end)} ({timezone.key} time)",
        *extra_lines,
    ]
    details = "".join(f"  {line}\n" for line in lines)
    return Email(
        recipient=event.recipient,
        subject=f"{heading}: {resource_name}, {start:%a %d %b} at {_clock(start)}",
        body=f"Hello,\n\n{opening}\n\n{details}\n{closing}Holdfast\n",
        message_id=f"<{kind}.{event.booking_id}@holdfast>",
    )


def _clock(moment: datetime) -> str:
    """A time on the location's clock, with its zone's abbreviation if the clock shows that time
    twice, as in the hour repeated when the clocks go back; without it, a booking across the change
    could read 01:45 to 01:15."""
    if moment.replace(fold=1 - moment.fold).utcoffset() == moment.utcoffset():
        return f"{moment:%H:%M}"
    return f"{moment:%H:%M %Z}"
