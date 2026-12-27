"""The API's logs and traces: a request that books, pays for or cancels a booking names it in its
log, and the API sends the last of its spans before its process ends."""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from httpx import AsyncClient, Response

from holdfast.bookings import main
from holdfast.bookings.core.config import ApiSettings

pytestmark = pytest.mark.anyio


async def test_each_request_that_books_pays_or_cancels_names_the_booking_in_its_log(
    client: AsyncClient,
    organisation: dict[str, Any],
    book: Callable[..., Awaitable[Response]],
    pay: Callable[..., Awaitable[Response]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Through the trace id each line carries, every line its request set off, in every service,
    can then be found from the booking's id alone."""
    caplog.set_level(logging.INFO, logger="holdfast.bookings.api.bookings")

    booking = (await book("09:00", "10:00")).json()
    await pay(booking)
    await client.post(f"/organisations/{organisation['id']}/bookings/{booking['id']}/cancel")

    assert [message for message in caplog.messages if booking["id"] in message] == [
        f"Booking {booking['id']} is held",
        f"Booking {booking['id']} is held",
        f"Booking {booking['id']} is cancelled",
    ]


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
        ApiSettings(
            database_url=database_url,
            jwt_secret="a-secret-for-this-test-alone-0123",
            redis_url="redis://127.0.0.1:1/0",
            public_url="http://test",
        )
    )
    async with app.router.lifespan_context(app):
        assert flushes == []

    assert flushes == [True]
