"""Expected failures, raised by any layer. The API maps each one to a problem response."""

from uuid import UUID


class DomainError(Exception):
    """A failure caused by the request rather than by a bug."""


class AuthenticationError(DomainError):
    """The caller could not be identified: missing, wrong or expired credentials."""


class PermissionDeniedError(DomainError):
    """The caller's role does not allow the action, or their current password is wrong."""


class EmailNotVerifiedError(PermissionDeniedError):
    """The caller may not book until they have verified their email address.

    Anyone can register an address they do not own, and each booking sends emails to it.
    """


class NotFoundError(DomainError):
    def __init__(self, entity: str, key: UUID | str) -> None:
        super().__init__(f"{entity} {key} was not found.")


class ConflictError(DomainError):
    """The request conflicts with the current state, such as a slug that is already taken."""


class InvalidBookingError(DomainError):
    """The requested booking breaks a booking rule."""


class BookingConflictError(ConflictError):
    """The requested period overlaps an active booking of the same resource."""


class TooManyBookingsError(ConflictError):
    """The member has reached the limit on upcoming bookings in the organisation."""


class IdempotencyKeyReusedError(DomainError):
    """The idempotency key was already used for a different booking request."""
