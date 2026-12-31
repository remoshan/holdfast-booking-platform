"""Reminders: when a confirmed booking's reminder is due, and whether to send it."""

from datetime import datetime, timedelta

from holdfast.bookings.domain.bookings import Booking, BookingStatus

REMINDER_LEAD = timedelta(hours=24)


def reminder_time(booking: Booking, now: datetime) -> datetime | None:
    """Return when a confirmed booking's reminder is due, or None if that time has passed."""
    remind_at = booking.period.start - REMINDER_LEAD
    return remind_at if remind_at > now else None


def needs_reminder(booking: Booking, now: datetime) -> bool:
    return booking.status is BookingStatus.CONFIRMED and now < booking.period.start
