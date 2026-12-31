"""ASGI middleware that rejects oversized request bodies with 413.

A declared Content-Length over the limit is rejected before any route runs, and a streamed body as
soon as it exceeds the limit, so a route never receives more. uvicorn discards a body that the
route does not read.

FastAPI's own limit is not enough. If a route ignores its body, as a DELETE does, the limit applies
only after the route has run, and its response is plain text without the security headers.
"""

from fastapi import HTTPException, status
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from holdfast.bookings.api.errors import http_problem


class BodyLimitMiddleware:
    """ASGI middleware that rejects request bodies larger than `max_size` bytes."""

    def __init__(self, app: ASGIApp, max_size: int) -> None:
        self._app = app
        self._max_size = max_size

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        too_large = HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"The request body exceeds the limit of {self._max_size} bytes.",
        )
        content_length = Headers(scope=scope).get("content-length", "")
        if content_length.isdecimal() and int(content_length) > self._max_size:
            response = await http_problem(Request(scope), too_large)
            await response(scope, receive, send)
            return
        received = 0

        async def receive_within_limit() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > self._max_size:
                # FastAPI re-raises an HTTPException from reading the body, so http_problem
                # handles it.
                raise too_large
            return message

        await self._app(scope, receive_within_limit, send)
