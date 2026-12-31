"""Tests of the API's logs and traces."""

import logging

import pytest
from httpx import AsyncClient

from holdfast.bookings import main
from holdfast.bookings.core.config import ApiSettings
from tests.support import Book, Json, Pay

pytestmark = pytest.mark.anyio


async def test_each_request_that_books_pays_or_cancels_names_the_booking_in_its_log(
    client: AsyncClient,
    organisation: Json,
    book: Book,
    pay: Pay,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each log line carries a trace id, so the booking's id leads to the logs of every service."""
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
    """The process can end before the tracer provider's atexit flush, so the app flushes first."""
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
