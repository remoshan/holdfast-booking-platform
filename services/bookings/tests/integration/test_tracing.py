"""The API sends the last of its spans before its process ends."""

import pytest

from holdfast.bookings import main
from holdfast.bookings.core.config import ApiSettings

pytestmark = pytest.mark.anyio


async def test_the_api_sends_its_last_spans_as_it_shuts_down(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before uvicorn ends the process, which can be too soon for the tracer provider's own
    flush at exit."""
    flushes: list[bool] = []

    class Provider:
        def force_flush(self) -> bool:
            flushes.append(True)
            return True

    monkeypatch.setattr(main, "configure_tracing", Provider)
    app = main.create_app(
        ApiSettings(database_url=database_url, jwt_secret="a-secret-for-this-test-alone-0123")
    )
    async with app.router.lifespan_context(app):
        assert flushes == []

    assert flushes == [True]
