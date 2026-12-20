"""Settings refuse a value they cannot use without printing it, since some are secrets."""

import pytest
from pydantic import ValidationError

from holdfast.bookings.core.config import ApiSettings


def test_refused_settings_are_not_printed() -> None:
    with pytest.raises(ValidationError) as refused:
        ApiSettings(
            database_url="mysql://holdfast:hunter2-password@db/holdfast",
            jwt_secret="too-short-a-secret",
            redis_url="redis://redis:6379/0",
            public_url="http://localhost:8000",
        )

    assert "hunter2-password" not in str(refused.value)
    assert "too-short-a-secret" not in str(refused.value)
