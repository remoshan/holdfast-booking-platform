"""Expected failures raised by the domain and services; the API maps each one to an HTTP problem."""

from uuid import UUID


class DomainError(Exception):
    """A failure caused by the request rather than by a bug."""


class AuthenticationError(DomainError):
    """The caller could not be identified: missing, wrong or expired credentials."""


class PermissionDeniedError(DomainError):
    """The caller is known but may not do this: their role in the organisation is too low, or the
    current password they gave is wrong."""


class EmailNotVerifiedError(PermissionDeniedError):
    """The caller has not yet opened a link emailed to their address, so may not book: anyone
    can register with someone else's address, and bookings send it emails."""


class NotFoundError(DomainError):
    def __init__(self, entity: str, key: UUID | str) -> None:
        super().__init__(f"{entity} {key} was not found.")


class ConflictError(DomainError):
    """The request clashes with the current state, such as a slug that is already taken."""


class InvalidBookingError(DomainError):
    """The requested booking breaks one of the booking rules."""


class BookingConflictError(ConflictError):
    """The requested period overlaps an active booking of the same resource."""


class TooManyBookingsError(ConflictError):
    """The member already holds as many upcoming bookings in the organisation as anyone may."""


class IdempotencyKeyReusedError(DomainError):
    """An idempotency key that already made a booking came with a different booking request."""
