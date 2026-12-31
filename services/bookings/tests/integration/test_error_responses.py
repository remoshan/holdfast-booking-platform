import logging
import socket
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, status
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError, InterfaceError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from holdfast.bookings import main
from holdfast.bookings.api.security_headers import SECURITY_HEADERS
from holdfast.bookings.core.config import ApiSettings
from holdfast.bookings.core.security import issue_access_token
from holdfast.bookings.repositories import organisations
from tests.support import JWT_SECRET, Json

pytestmark = pytest.mark.anyio

PROBLEM_MEDIA_TYPE = "application/problem+json"
JSON_BODY = {"Content-Type": "application/json"}


async def test_unknown_route_returns_a_problem(client: AsyncClient) -> None:
    response = await client.get("/nowhere")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.headers["Content-Type"] == PROBLEM_MEDIA_TYPE
    assert response.json() == {
        "type": "about:blank",
        "title": "Not Found",
        "status": 404,
        "detail": "Not Found",
        "instance": "/nowhere",
    }


async def test_wrong_method_returns_a_problem_that_lists_the_allowed_methods(
    client: AsyncClient,
) -> None:
    response = await client.delete("/auth/login")

    assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
    assert response.headers["Content-Type"] == PROBLEM_MEDIA_TYPE
    assert response.headers["Allow"] == "POST"


async def test_validation_problems_point_at_each_invalid_input(client: AsyncClient) -> None:
    response = await client.post(
        "/organisations",
        json={"name": "Acme", "slug": "Not A Slug", "currency": "EUR", "colour": "red"},
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    problem = response.json()
    assert problem["type"].endswith("#validation-error")
    assert [error.get("pointer") for error in problem["errors"]] == ["#/slug", "#/colour"]


async def test_a_body_that_is_not_json_is_pointed_at_as_a_whole(
    anonymous_client: AsyncClient,
) -> None:
    """The parser reports an offset into the body, which a JSON pointer cannot express."""
    response = await anonymous_client.post("/auth/login", content=b'{"email": }', headers=JSON_BODY)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert [error["pointer"] for error in response.json()["errors"]] == ["#"]


async def test_openapi_documents_errors_as_problem_details(client: AsyncClient) -> None:
    schema = (await client.get("/openapi.json")).json()

    responses = schema["paths"]["/organisations"]["post"]["responses"]
    assert list(responses["4XX"]["content"]) == [PROBLEM_MEDIA_TYPE]
    assert "422" not in responses  # FastAPI's own validation error format is never returned


async def test_an_unexpected_error_is_logged_and_hidden_behind_a_500_with_the_security_headers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _app_failing_with(RuntimeError("connection string with a password"))
    async with _client_of(app, raise_app_exceptions=False) as client:
        response = await client.get("/fail")

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.headers["Content-Type"] == PROBLEM_MEDIA_TYPE
    assert response.json()["detail"] == "An unexpected error occurred."
    assert "password" not in response.text
    assert {name: response.headers.get(name) for name in SECURITY_HEADERS} == SECURITY_HEADERS
    [logged] = [record for record in caplog.records if record.name.startswith("holdfast")]
    assert logged.exc_info
    assert isinstance(logged.exc_info[1], RuntimeError)


async def test_validation_problems_repeat_no_value_from_the_body(
    anonymous_client: AsyncClient, client: AsyncClient, organisation: Json, location_request: Json
) -> None:
    """A value could be a secret typed into the wrong field, so the response must not repeat it.

    Pydantic's own messages would repeat a time zone or a part of an email address.
    """
    registration = await anonymous_client.post(
        "/auth/register",
        json={"email": "ada@hunter2" + chr(0xA9) + "secret.com", "password": "a long passphrase"},
    )
    unknown_zone = await client.post(
        f"/organisations/{organisation['id']}/locations",
        json=location_request | {"timezone": "Mars/Olympus_Mons"},
    )
    path_like_zone = await client.post(
        f"/organisations/{organisation['id']}/locations",
        json=location_request | {"timezone": "Europe/../London"},
    )

    assert [registration.status_code, unknown_zone.status_code, path_like_zone.status_code] == [
        status.HTTP_422_UNPROCESSABLE_CONTENT
    ] * 3
    assert "hunter2" not in registration.text
    assert "Olympus" not in unknown_zone.text
    assert "Europe/../London" not in path_like_zone.text


async def test_a_body_over_16_kib_is_refused_as_soon_as_it_is_too_long(
    anonymous_client: AsyncClient,
) -> None:
    """A declared length is checked before any route runs, and a streamed body as it arrives.

    The rest of a streamed body is not read once it exceeds the limit.
    """
    sent: list[bytes] = []

    async def stream() -> AsyncIterator[bytes]:
        for _ in range(1024):
            sent.append(b" " * 1024)
            yield sent[-1]

    announced = await anonymous_client.post(
        "/auth/register", content=b" " * (16 * 1024 + 1), headers=JSON_BODY
    )
    streamed = await anonymous_client.post("/auth/register", content=stream(), headers=JSON_BODY)
    at_the_limit = await anonymous_client.post(
        "/auth/register", content=b"{" + b" " * (16 * 1024 - 2) + b"}", headers=JSON_BODY
    )

    for refused in (announced, streamed):
        assert refused.status_code == status.HTTP_413_CONTENT_TOO_LARGE
        assert refused.headers["Content-Type"] == PROBLEM_MEDIA_TYPE
        assert refused.headers["Cache-Control"] == "no-store"
    assert len(sent) < 20
    assert at_the_limit.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_a_route_that_reads_no_body_does_not_run_for_one_over_16_kib(
    client: AsyncClient, organisation: Json, location: Json
) -> None:
    """The route ignores the body, so only a check before routing can stop the request."""
    path = f"/organisations/{organisation['id']}/locations/{location['id']}"

    response = await client.request(
        "DELETE", path, content=b" " * (16 * 1024 + 1), headers=JSON_BODY
    )

    assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
    assert (await client.get(path)).status_code == status.HTTP_200_OK


async def test_requests_fail_fast_with_503_while_the_database_is_unreachable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Nothing listens on port 1, so every connection is refused.
    app = _app_with_database_at("postgresql+asyncpg://holdfast:holdfast@127.0.0.1:1/holdfast")
    async with _signed_in(app) as client:
        response = await client.get("/users/me")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.headers["Content-Type"] == PROBLEM_MEDIA_TYPE
    assert response.headers["Retry-After"] == "5"
    assert _logged_problems(caplog) == ["WARNING"]


async def test_requests_fail_within_the_timeout_if_the_database_never_responds(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The connection opens, but the server never answers, as when a network drops packets.

    Without DATABASE_WAIT, the request would block for a minute, asyncpg's default timeout.
    """
    monkeypatch.setattr(main, "DATABASE_WAIT", timedelta(milliseconds=500))
    # The kernel completes the connection, but the socket never accepts it, so nothing answers.
    with socket.create_server(("127.0.0.1", 0)) as silent:
        port = silent.getsockname()[1]
        app = _app_with_database_at(f"postgresql+asyncpg://holdfast:holdfast@127.0.0.1:{port}/x")
        async with _signed_in(app) as client:
            started = time.monotonic()
            response = await client.get("/users/me")
            waited = time.monotonic() - started
            pool_wait = app.state.engine.pool.timeout()

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert waited < 5
    assert pool_wait == 0.5
    assert "TimeoutError" in caplog.text


@pytest.fixture
def short_statement_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make Postgres cancel the API's statements after half a second."""
    monkeypatch.setattr(main, "STATEMENT_TIMEOUT", timedelta(milliseconds=500))


# Runs before the app fixture, which reads the timeout when the app starts.
@pytest.mark.usefixtures("short_statement_timeout")
async def test_a_blocked_statement_is_cancelled_and_returns_503(
    app: FastAPI, client: AsyncClient, organisation: Json, caplog: pytest.LogCaptureFixture
) -> None:
    async with app.state.sessions() as session, session.begin():
        await organisations.lock(session, UUID(organisation["id"]))
        response = await client.put(
            f"/organisations/{organisation['id']}",
            json={"name": "Renamed while locked", "slug": organisation["slug"]},
        )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.headers["Retry-After"] == "5"
    assert _logged_problems(caplog) == ["WARNING"]
    # Postgres cancelled the statement; the client did not time out.
    assert "statement timeout" in caplog.text
    # The statement's parameters must not reach the log.
    assert "Renamed while locked" not in caplog.text


class _PostgresError(Exception):
    """An error with a SQLSTATE, as asyncpg raises for an error that Postgres reports."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__(f"SQLSTATE {sqlstate}")
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    "error",
    [
        PoolTimeoutError(),
        TimeoutError(),
        DBAPIError("SELECT 1", None, Exception("connection lost"), connection_invalidated=True),
        DBAPIError("SELECT 1", None, _PostgresError("08006")),
        DBAPIError("SELECT 1", None, _PostgresError("53300")),
        DBAPIError("SELECT 1", None, _PostgresError("57014")),
    ],
    ids=[
        "no pooled connection in time",
        "no connection in time",
        "connection lost",
        "connection failure",
        "too many connections",
        "statement cancelled",
    ],
)
async def test_an_unavailable_database_returns_503(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    async with _client_of(_app_failing_with(error), raise_app_exceptions=False) as client:
        response = await client.get("/fail")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _logged_problems(caplog) == ["WARNING"]


@pytest.mark.parametrize(
    "error",
    [
        DBAPIError("SELECT 1", None, _PostgresError("23505")),
        DBAPIError("SELECT 1", None, _PostgresError("42P01")),
        InterfaceError("SELECT 1", None, Exception("unsupported authentication method")),
    ],
    ids=["a constraint no repository maps", "a missing table", "a misconfigured client"],
)
async def test_any_other_database_error_is_logged_and_raised_again(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """The error is logged with its traceback and raised again after the 500 response.

    The server then reports it as well, and the request's span records its type.
    """
    async with _client_of(_app_failing_with(error)) as client:
        with pytest.raises(type(error)):
            await client.get("/fail")

    assert _logged_problems(caplog) == ["ERROR"]


def _app_failing_with(error: Exception) -> FastAPI:
    app = _app_with_database_at("postgresql+asyncpg://unused@localhost/unused")

    @app.get("/fail")
    async def fail() -> None:
        raise error

    return app


def _client_of(app: FastAPI, *, raise_app_exceptions: bool = True) -> AsyncClient:
    transport = ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
    return AsyncClient(transport=transport, base_url="http://test")


def _app_with_database_at(database_url: str) -> FastAPI:
    return main.create_app(
        ApiSettings(
            database_url=database_url,
            jwt_secret=JWT_SECRET,
            redis_url="redis://127.0.0.1:1/0",
            public_url="http://test",
        )
    )


@asynccontextmanager
async def _signed_in(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Yield a client of the running app, signed in as a user that does not exist."""
    token = issue_access_token(uuid4(), JWT_SECRET, datetime.now(UTC))
    async with app.router.lifespan_context(app), _client_of(app) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        yield client


def _logged_problems(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.levelname
        for record in caplog.records
        if record.name.startswith("holdfast") and record.levelno >= logging.WARNING
    ]
