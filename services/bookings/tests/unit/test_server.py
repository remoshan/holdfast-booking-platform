"""Tests of how the API's process starts uvicorn."""

from typing import Any

import pytest
import uvicorn

from holdfast.bookings import server
from holdfast.observability.logs import logging_config


def test_the_api_runs_uvicorn_with_shared_logging_and_no_server_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: runs.append((args, kwargs)))

    server.main()

    [(args, settings)] = runs
    assert args == ("holdfast.bookings.main:create_app",)
    assert settings["factory"] is True
    assert settings["log_config"] == logging_config()
    assert settings["reset_contextvars"] is True
    assert settings["server_header"] is False
