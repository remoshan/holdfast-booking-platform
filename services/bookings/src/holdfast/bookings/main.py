"""Application factory: builds the FastAPI app, traces its requests and owns the lifetime of its
database engine and its rate limiter."""

import asyncio
from collections.abc import AsyncIterator, MutableMapping
from contextlib import asynccontextmanager
from importlib import metadata
from typing import Any

from fastapi import FastAPI
from opentelemetry import propagate
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from holdfast.bookings.api import (
    auth,
    bookings,
    documentation,
    health,
    locations,
    memberships,
    organisations,
    resources,
    users,
)
from holdfast.bookings.api.errors import PROBLEM_HANDLERS, PROBLEM_RESPONSES
from holdfast.bookings.api.security_headers import SecurityHeaders
from holdfast.bookings.core.config import ApiSettings
from holdfast.bookings.core.rate_limits import RateLimiter
from holdfast.observability.tracing import NoPropagation, configure_tracing


def create_app(settings: ApiSettings | None = None) -> FastAPI:
    settings = settings or ApiSettings()
    tracer_provider = configure_tracing()
    # Requests come from anywhere, so each starts a trace of its own. Continuing a trace its
    # client named would let the client switch tracing off for all the request sets off, or send
    # state of its own, in a tracestate header, along with it into every service.
    propagate.set_global_textmap(NoPropagation())

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_async_engine(str(settings.database_url))
        app.state.engine = engine
        app.state.sessions = async_sessionmaker(engine)
        rate_limiter = RateLimiter(str(settings.redis_url), settings.jwt_secret.get_secret_value())
        app.state.rate_limiter = rate_limiter
        yield
        await rate_limiter.close()
        await engine.dispose()
        if tracer_provider is not None:
            # Now, while uvicorn shuts down: unless it runs as PID 1, the signal it raises again
            # once it has stopped ends the process before the provider's own flush at exit.
            await asyncio.to_thread(tracer_provider.force_flush)

    app = FastAPI(
        title="Holdfast",
        summary="Multi-tenant booking for shared spaces that never double-books.",
        version=metadata.version("holdfast-bookings"),
        lifespan=lifespan,
        exception_handlers=PROBLEM_HANDLERS,
        responses=PROBLEM_RESPONSES,
        # FastAPI's own tracing gives each request a span, which everything the request queues or
        # sends continues. Its spans for each step inside a request, such as resolving
        # dependencies, would only crowd the trace.
        telemetry={"operation_spans": False, "exclude": _is_a_health_check},
        # FastAPI's own pages are off: the documentation router serves Swagger UI under a content
        # security policy of its own, and ReDoc would load more code from elsewhere.
        docs_url=None,
        redoc_url=None,
    )
    app.add_middleware(SecurityHeaders)
    app.state.settings = settings
    for router in (
        health.router,
        documentation.router,
        auth.router,
        users.router,
        organisations.router,
        memberships.router,
        locations.router,
        resources.router,
        bookings.router,
    ):
        app.include_router(router)
    return app


def _is_a_health_check(scope: MutableMapping[str, Any]) -> bool:
    """Health checks come every few seconds, and their traces would only bury the rest."""
    return bool(scope.get("path") == "/health")
