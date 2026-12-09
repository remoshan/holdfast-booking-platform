"""The rate limits' answers, without Redis: what client a request counts as, and how a refusal
tells the client how long to wait."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request

from holdfast.bookings.api.rate_limits import BOOKING_PER_MEMBER, client_address, stay_within
from holdfast.bookings.core.rate_limits import RateLimiter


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
