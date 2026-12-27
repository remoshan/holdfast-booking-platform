"""Holds request bodies to a size, answering 413: before any route runs when a request announces a
longer body, and once more than the size has been read of one that streams in without announcing
its length, so the API never buffers more. A route that takes no body never reads one, and uvicorn
throws it away.

FastAPI has a limit of its own, but it refuses a body that announces its length only once the
response starts: after a route that reads no body, such as a DELETE, has done its work, and in
plain text, from outside the API's middleware."""

from fastapi import HTTPException, status
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from holdfast.bookings.api.errors import http_problem


class BodyLimit:
    """ASGI middleware that refuses a request body announced, or read, beyond max_size bytes."""

    def __init__(self, app: ASGIApp, max_size: int) -> None:
        self._app = app
        self._max_size = max_size

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        too_large = HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"The body is longer than the {self._max_size} bytes the API reads.",
        )
        announced = Headers(scope=scope).get("content-length", "")
        if announced.isdigit() and int(announced) > self._max_size:
            response = await http_problem(Request(scope), too_large)
            await response(scope, receive, send)
            return
        received = 0

        async def receive_within_limit() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > self._max_size:
                # FastAPI lets an HTTPException raised while it reads the body through as it is.
                raise too_large
            return message

        await self._app(scope, receive_within_limit, send)
