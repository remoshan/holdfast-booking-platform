"""ASGI middleware that adds the client's address to every log line of a request.

uvicorn's access log is not enough: it has no line for a client that disconnects before the
response starts, although the request keeps running and can log security events.
"""

from starlette.types import ASGIApp, Receive, Scope, Send

from holdfast.observability.logs import CLIENT_ADDRESS


class LogContextMiddleware:
    """ASGI middleware that sets CLIENT_ADDRESS for each HTTP request."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        client = scope.get("client")
        if scope["type"] == "http" and client is not None:
            # Not reset afterwards: the handler for unexpected errors runs outside the app's
            # middleware and logs after this returns. The address does not leak into other
            # requests, because uvicorn runs each in a fresh context (see server.py).
            CLIENT_ADDRESS.set(client[0])
        await self._app(scope, receive, send)
