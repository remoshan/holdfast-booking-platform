"""How often a client may try to register or log in, and a member book, before the API answers
429 Too Many Requests, with Retry-After saying how many seconds to wait.

The limits on registering and logging in guard passwords and the work of hashing them, so they
fail securely: while Redis cannot count, those requests are refused with 503. The limit on booking
guards resources against floods, so booking goes on unlimited instead."""

import ipaddress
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

UNCOUNTED_RETRY_AFTER = timedelta(seconds=5)
"""How long a request refused because Redis could not count it is asked to wait."""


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
