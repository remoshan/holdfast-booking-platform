"""Every line the API writes while serving a request names the request's client, as uvicorn reports
its address, behind trusted proxies too. uvicorn writes no access line for a request whose client
hangs up before the answer starts, yet the request runs on, and the security events it logs must
still say where it came from."""

from starlette.types import ASGIApp, Receive, Scope, Send

from holdfast.observability.logs import CLIENT


class ClientInLogs:
    """ASGI middleware that names each request's client in the lines written while serving it."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        client = scope.get("client")
        if scope["type"] == "http" and client is not None:
            # Never reset: the handler of unexpected errors, outside every middleware, writes its
            # line after this returns. uvicorn runs each request in a context of its own
            # (server.py), so the value ends with its request.
            CLIENT.set(client[0])
        await self._app(scope, receive, send)
