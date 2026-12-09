"""The concurrency suite races many booking requests by one member at the same moment, more than
the booking rate limit lets through, so here the limit lets every one of them through."""

import sys
from dataclasses import replace

import pytest

from holdfast.bookings.api import rate_limits


@pytest.fixture(autouse=True)
def unlimited_booking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        rate_limits, "BOOKING_PER_MEMBER", replace(rate_limits.BOOKING_PER_MEMBER, hits=sys.maxsize)
    )
