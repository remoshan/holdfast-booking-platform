"""Password hashing, access tokens, refresh tokens and email verification tokens."""

import asyncio
import hashlib
import secrets
from datetime import datetime, timedelta
from functools import cache
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

ACCESS_TOKEN_LIFETIME = timedelta(minutes=15)
# Counted from the login: refreshing a sign-in does not extend it.
SIGN_IN_LIFETIME = timedelta(days=30)
# Long enough for a user who reads the email the next day.
VERIFICATION_LINK_LIFETIME = timedelta(days=2)
_SIGNING_ALGORITHM = "HS256"

# Argon2id is slow by design, so hashing runs in a thread to keep the event loop free.
_password_hasher = PasswordHasher()


async def hash_password(password: str) -> str:
    return await asyncio.to_thread(_password_hasher.hash, password)


async def verify_password(password_hash: str | None, password: str) -> bool:
    """Check a password against its hash. Without a hash, take the same time and return False.

    A faster response for an email address without an account would reveal which addresses have one.
    """
    return await asyncio.to_thread(_verify, password_hash, password)


def _verify(password_hash: str | None, password: str) -> bool:
    # _dummy_hash() is called here, in the thread, because its first call computes a hash.
    try:
        _password_hasher.verify(password_hash or _dummy_hash(), password)
    except VerificationError:
        return False
    return password_hash is not None


def password_needs_rehash(password_hash: str) -> bool:
    """Return whether the hash was made with outdated settings and should be replaced."""
    return _password_hasher.check_needs_rehash(password_hash)


@cache
def _dummy_hash() -> str:
    return _password_hasher.hash("a password that belongs to no account")


def issue_access_token(user_id: UUID, secret: str, now: datetime) -> str:
    claims = {"sub": str(user_id), "iat": now, "exp": now + ACCESS_TOKEN_LIFETIME}
    return jwt.encode(claims, secret, algorithm=_SIGNING_ALGORITHM)


def read_access_token(token: str, secret: str) -> UUID | None:
    """Return the user id from an access token, or None if it is forged, malformed or expired."""
    try:
        # Accepting only the signing algorithm rejects forged tokens that declare "alg: none".
        claims = jwt.decode(
            token,
            secret,
            algorithms=[_SIGNING_ALGORITHM],
            options={"require": ["sub", "iat", "exp"]},
        )
        return UUID(claims["sub"])
    except jwt.InvalidTokenError, ValueError:
        return None


def new_random_token() -> str:
    """Return a new refresh or verification token: 256 random bits as 43 URL-safe characters."""
    return secrets.token_urlsafe(32)


def hash_random_token(token: str) -> str:
    """Hash a random token for storage, so that a leaked hash cannot be used as the token.

    SHA-256 is enough: a 256-bit random token cannot be guessed, unlike a password.
    """
    return hashlib.sha256(token.encode()).hexdigest()
