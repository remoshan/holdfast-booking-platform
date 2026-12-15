"""Settings refuse a value they cannot use without printing it, since some are secrets."""

import pytest
from pydantic import ValidationError

from holdfast.notifications.config import DatabaseSettings


def test_refused_settings_are_not_printed() -> None:
    with pytest.raises(ValidationError) as refused:
        # Short: pydantic cuts the middle out of a long value it prints.
        DatabaseSettings(database_url="mysql://holdfast:hunter2-password@db/x")

    assert "hunter2-password" not in str(refused.value)
