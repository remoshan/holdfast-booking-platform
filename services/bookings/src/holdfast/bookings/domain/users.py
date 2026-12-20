"""People who book resources, and the sign-in sessions their refresh tokens belong to."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True, slots=True)
class User:
    id: UUID
    email: str
    created_at: datetime
    email_verified_at: datetime | None
    """When the user opened a link emailed to the address; until then, they may not book."""


@dataclass(frozen=True, slots=True)
class RefreshTokenFamily:
    """The chain of refresh tokens one sign-in produces, each token replacing the one before."""

    id: UUID
    user_id: UUID
    ends_at: datetime
    """When the sign-in ends, however often it is refreshed: its tokens all expire then."""


@dataclass(frozen=True, slots=True)
class StoredRefreshToken:
    """A refresh token as stored: the sign-in it belongs to, whose that is, and whether the token
    has been exchanged."""

    family_id: UUID
    user_id: UUID
    used: bool
