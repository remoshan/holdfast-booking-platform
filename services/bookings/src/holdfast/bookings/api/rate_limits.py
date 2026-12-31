"""The API's rate limits. A request over a limit gets 429 with a Retry-After header.

Limits that protect passwords, the threads that hash them, mailboxes or the privacy of accounts
fail closed: while Redis is unavailable, their requests get 503. The others protect capacity and
fail open.
"""

import ipaddress
import logging
import math
from datetime import timedelta

from fastapi import HTTPException, Request, status

from holdfast.bookings.core.rate_limits import RateLimit, RateLimiter, RateLimiterUnavailableError

# Slows password guessing against one account, however many clients take part.
LOGIN_PER_EMAIL = RateLimit("login-email", hits=10, window=timedelta(minutes=15), fails_open=False)
# Slows one client that tries passwords against many accounts.
LOGIN_PER_CLIENT = RateLimit("login-client", hits=30, window=timedelta(minutes=1), fails_open=False)
# Stops one client from creating accounts in bulk, and from occupying the threads that hash
# passwords, which logins need as well.
REGISTRATION_PER_CLIENT = RateLimit(
    "registration-client", hits=20, window=timedelta(hours=1), fails_open=False
)
# Stops one user from flooding resources with bookings and holds.
BOOKING_PER_USER = RateLimit("booking-user", hits=20, window=timedelta(minutes=1), fails_open=True)
# Slows an attacker who has a stolen access token and guesses the current password, in order to
# change it and lock the owner out.
PASSWORD_CHANGE_PER_USER = RateLimit(
    "password-change-user", hits=10, window=timedelta(minutes=15), fails_open=False
)
# Stops a user who registered another person's address from flooding it with verification emails.
# Registration sends only one, because an address can be registered only once.
VERIFICATION_EMAIL_PER_USER = RateLimit(
    "verification-email-user", hits=5, window=timedelta(days=1), fails_open=False
)
# Adding a member returns 404 if no account has the email address, which reveals which addresses
# have one. The limit slows a client that tries many addresses, however many accounts it registers.
MEMBER_ADDITION_PER_CLIENT = RateLimit(
    "member-addition-client", hits=100, window=timedelta(hours=1), fails_open=False
)
# The same for one account, however many clients it uses.
MEMBER_ADDITION_PER_USER = RateLimit(
    "member-addition-user", hits=50, window=timedelta(hours=1), fails_open=False
)
# Stops one client from creating organisations in bulk and claiming their slugs, however many
# accounts it registers.
ORGANISATION_CREATION_PER_CLIENT = RateLimit(
    "organisation-creation-client", hits=30, window=timedelta(days=1), fails_open=True
)
# The same for one account, however many clients it uses.
ORGANISATION_CREATION_PER_USER = RateLimit(
    "organisation-creation-user", hits=10, window=timedelta(days=1), fails_open=True
)
# Stops one client from filling the database with locations and resources, which share this limit,
# however many accounts it registers.
SETUP_PER_CLIENT = RateLimit("setup-client", hits=1000, window=timedelta(hours=1), fails_open=True)
# The same for one account, however many clients it uses. One hour's allowance is enough to set up
# even a large site.
SETUP_PER_USER = RateLimit("setup-user", hits=500, window=timedelta(hours=1), fails_open=True)
# Slows a client that refreshes in a loop: every refresh adds a row that is kept for as long as the
# sign-in lasts. A client needs new tokens only every 15 minutes. The limit is per sign-in, so that
# clients behind one address cannot use up each other's allowance.
REFRESH_PER_SIGN_IN = RateLimit(
    "refresh-sign-in", hits=10, window=timedelta(minutes=1), fails_open=True
)

# The Retry-After of a request that is refused because Redis could not count it.
UNAVAILABLE_RETRY_AFTER = timedelta(seconds=5)

logger = logging.getLogger(__name__)


async def enforce(rate_limiter: RateLimiter, limit: RateLimit, key: str) -> None:
    """Count a request against the limit, and raise HTTPException if it must be refused.

    The status is 429 if the key is over the limit, and 503 if Redis could not count the request and
    the limit does not fail open.
    """
    try:
        wait = await rate_limiter.hit(limit, key)
    except RateLimiterUnavailableError as error:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The service is temporarily unavailable. Retry after the number of seconds in the"
            " Retry-After header.",
            headers={"Retry-After": _seconds(UNAVAILABLE_RETRY_AFTER)},
        ) from error
    if wait is not None:
        # Names the limit but not the key, which may be an email address.
        logger.warning("A request over the %s limit was refused", limit.name)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many requests. Retry after the number of seconds in the Retry-After header.",
            headers={"Retry-After": _seconds(wait)},
        )


def client_address(request: Request) -> str:
    """Return the client's address, or its /64 network if it uses IPv6.

    One host can control a whole /64, so the network counts as one client. Behind a proxy, uvicorn
    reads the address from X-Forwarded-For, but only if FORWARDED_ALLOW_IPS names the proxy.
    """
    host = request.client.host if request.client else "unknown"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((address, 64), strict=False))
    return str(address)


def _seconds(wait: timedelta) -> str:
    """Round up to whole seconds, so that a client that waits that long does not retry too early."""
    return str(math.ceil(wait.total_seconds()))
