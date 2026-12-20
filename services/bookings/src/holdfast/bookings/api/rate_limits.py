"""How often a client may register or log in, a user change their password or ask for a
verification email, a sign-in refresh its tokens, a client or a user add members or create
organisations, locations and resources, or a member book, before the API answers 429 Too Many
Requests, with Retry-After saying how many seconds to wait.

The limits on registering, logging in, changing the password, verification emails and adding
members guard passwords, the work of hashing them, mailboxes, and which emails have accounts,
so they fail securely: while Redis cannot count, those requests are refused with 503. The
others guard the database and resources against floods, so those requests go on unlimited
instead."""

import ipaddress
import logging
import math
from datetime import timedelta

from fastapi import HTTPException, Request, status

from holdfast.bookings.core.rate_limits import RateLimit, RateLimiter, UncountedHitError

LOGIN_PER_EMAIL = RateLimit("login-email", hits=10, window=timedelta(minutes=15), fails_open=False)
"""Slows guessing the password of one account, from however many clients."""
LOGIN_PER_CLIENT = RateLimit("login-client", hits=30, window=timedelta(minutes=1), fails_open=False)
"""Slows one client trying passwords across many accounts."""
REGISTRATION_PER_CLIENT = RateLimit(
    "registration-client", hits=20, window=timedelta(hours=1), fails_open=False
)
"""Stops one client creating accounts by the thousand, and tying up the threads that hash
passwords, which logging in waits on too."""
BOOKING_PER_MEMBER = RateLimit(
    "booking-member", hits=20, window=timedelta(minutes=1), fails_open=True
)
"""Stops one member flooding resources with bookings, and so with holds."""
PASSWORD_CHANGE_PER_USER = RateLimit(
    "password-change-user", hits=10, window=timedelta(minutes=15), fails_open=False
)
"""Slows guessing an account's current password with an access token taken from it, which a
change would need to lock its owner out."""
VERIFICATION_EMAIL_PER_USER = RateLimit(
    "verification-email-user", hits=5, window=timedelta(days=1), fails_open=False
)
"""Stops whoever registered someone else's address from flooding it with verification emails.
Registering sends the first, and an address can register only once."""
MEMBER_ADDITION_PER_CLIENT = RateLimit(
    "member-addition-client", hits=100, window=timedelta(hours=1), fails_open=False
)
"""Slows one client checking which emails have accounts by adding them as members, since an email
without one is refused with 404, however many accounts the client registers to do it."""
MEMBER_ADDITION_PER_USER = RateLimit(
    "member-addition-user", hits=50, window=timedelta(hours=1), fails_open=False
)
"""The same for one account, however many clients it uses."""
ORGANISATION_CREATION_PER_CLIENT = RateLimit(
    "organisation-creation-client", hits=30, window=timedelta(days=1), fails_open=True
)
"""Stops one client creating organisations, each a tenant with a slug of its own, by the
thousand, however many accounts it registers to do it."""
ORGANISATION_CREATION_PER_USER = RateLimit(
    "organisation-creation-user", hits=10, window=timedelta(days=1), fails_open=True
)
"""The same for one account, however many clients it uses."""
SETUP_PER_CLIENT = RateLimit("setup-client", hits=1000, window=timedelta(hours=1), fails_open=True)
"""Stops one client filling the database with locations and resources, which count together,
however many accounts it registers to do it."""
SETUP_PER_USER = RateLimit("setup-user", hits=500, window=timedelta(hours=1), fails_open=True)
"""The same for one account, however many clients it uses. An hour is enough to set up even a
large site."""
REFRESH_PER_SIGN_IN = RateLimit(
    "refresh-sign-in", hits=10, window=timedelta(minutes=1), fails_open=True
)
"""Slows one sign-in turning its refresh token over in a loop, each turn a row the sign-in keeps
while it lasts; a client needs new tokens every 15 minutes, so ten a minute is room to spare. It
counts per sign-in rather than per client, so that no one else behind an address can use it up."""

UNCOUNTED_RETRY_AFTER = timedelta(seconds=5)
"""How long a request refused because Redis could not count it is asked to wait."""

logger = logging.getLogger(__name__)


async def stay_within(rate_limiter: RateLimiter, limit: RateLimit, key: str) -> None:
    """Count a request against the limit, and refuse it with 429 if its key is over the limit, or
    with 503 if Redis could not count it and the limit does not fail open."""
    try:
        wait = await rate_limiter.hit(limit, key)
    except UncountedHitError as error:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Unavailable for a moment. Try again once the seconds in Retry-After have passed.",
            headers={"Retry-After": _seconds(UNCOUNTED_RETRY_AFTER)},
        ) from error
    if wait is not None:
        # The limit's name, not the key, which may be an email address.
        logger.warning("A request over the %s limit was refused", limit.name)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many requests. Try again once the seconds in Retry-After have passed.",
            headers={"Retry-After": _seconds(wait)},
        )


def client_address(request: Request) -> str:
    """The client a request came from, as uvicorn reports its address. Behind a proxy, uvicorn
    reads it from X-Forwarded-For, but only from the proxies FORWARDED_ALLOW_IPS names. One host
    can hold a whole IPv6 /64, so the /64 counts as one client."""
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
    """Whole seconds, rounded up, so that a client that waits them is not early."""
    return str(math.ceil(wait.total_seconds()))
