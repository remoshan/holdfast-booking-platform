"""The rate limits' answers, without Redis: the limits themselves, what client a request counts
as, and how a refusal tells the client how long to wait."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request

from holdfast.bookings.api import rate_limits
from holdfast.bookings.api.rate_limits import BOOKING_PER_MEMBER, client_address, stay_within
from holdfast.bookings.core.rate_limits import RateLimit, RateLimiter


def test_the_limits_are_the_ones_the_readme_lists() -> None:
    """Every limit, written out here, so that loosening one, or adding one, fails the test."""
    limits = {
        name: (limit.name, limit.hits, limit.window, limit.fails_open)
        for name, limit in vars(rate_limits).items()
        if isinstance(limit, RateLimit)
    }

    assert limits == {
        "LOGIN_PER_EMAIL": ("login-email", 10, timedelta(minutes=15), False),
        "LOGIN_PER_CLIENT": ("login-client", 30, timedelta(minutes=1), False),
        "REGISTRATION_PER_CLIENT": ("registration-client", 20, timedelta(hours=1), False),
        "BOOKING_PER_MEMBER": ("booking-member", 20, timedelta(minutes=1), True),
        "PASSWORD_CHANGE_PER_USER": ("password-change-user", 10, timedelta(minutes=15), False),
        "VERIFICATION_EMAIL_PER_USER": ("verification-email-user", 5, timedelta(days=1), False),
        "MEMBER_ADDITION_PER_CLIENT": ("member-addition-client", 100, timedelta(hours=1), False),
        "MEMBER_ADDITION_PER_USER": ("member-addition-user", 50, timedelta(hours=1), False),
        "ORGANISATION_CREATION_PER_CLIENT": (
            "organisation-creation-client",
            30,
            timedelta(days=1),
            True,
        ),
        "ORGANISATION_CREATION_PER_USER": (
            "organisation-creation-user",
            10,
            timedelta(days=1),
            True,
        ),
        "SETUP_PER_CLIENT": ("setup-client", 1000, timedelta(hours=1), True),
        "SETUP_PER_USER": ("setup-user", 500, timedelta(hours=1), True),
        "REFRESH_PER_SIGN_IN": ("refresh-sign-in", 10, timedelta(minutes=1), True),
    }


@pytest.mark.parametrize(
    ("address", "client"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("2001:db8::1", "2001:db8::/64"),
        ("2001:db8::ffff:1", "2001:db8::/64"),
        ("testclient", "testclient"),
    ],
)
def test_a_request_counts_as_the_client_its_address_belongs_to(address: str, client: str) -> None:
    """An IPv4 address however it is written, and a whole IPv6 /64, since one host can hold one."""
    request = Request({"type": "http", "client": (address, 50000), "headers": []})

    assert client_address(request) == client


@pytest.mark.anyio
async def test_a_refusal_rounds_the_wait_up_so_that_a_client_that_waits_it_is_not_early() -> None:
    rate_limiter = AsyncMock(spec=RateLimiter)
    rate_limiter.hit.return_value = timedelta(seconds=1.2)

    with pytest.raises(HTTPException) as refused:
        await stay_within(rate_limiter, BOOKING_PER_MEMBER, "a key")

    assert (refused.value.status_code, refused.value.headers) == (429, {"Retry-After": "2"})
