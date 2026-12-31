"""Tests that a rejected setting is not printed, because some settings are secrets."""

import pytest
from pydantic import ValidationError

from holdfast.notifications.config import DatabaseSettings


def test_refused_settings_are_not_printed() -> None:
    with pytest.raises(ValidationError) as refused:
        # Short, because pydantic truncates long values in its error messages.
        DatabaseSettings(database_url="mysql://holdfast:hunter2-password@db/x")

    assert "hunter2-password" not in str(refused.value)
