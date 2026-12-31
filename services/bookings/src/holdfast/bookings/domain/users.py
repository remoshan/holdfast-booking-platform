"""Users, and the sign-ins that their refresh tokens belong to."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True, slots=True)
class User:
    id: UUID
    email: str
    created_at: datetime
    # None until the user opens a verification link. Booking requires a verified address.
    email_verified_at: datetime | None


@dataclass(frozen=True, slots=True)
class RefreshTokenFamily:
    """The refresh tokens of one sign-in, each replacing the one before it."""

    id: UUID
    user_id: UUID
    # All tokens of the family expire at this time, so refreshing does not extend the sign-in.
    ends_at: datetime


@dataclass(frozen=True, slots=True)
class StoredRefreshToken:
    """A refresh token as stored: its sign-in, its user and whether it has been exchanged."""

    family_id: UUID
    user_id: UUID
    used: bool
