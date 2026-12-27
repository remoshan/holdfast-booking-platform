"""Security headers: every response carries them, and the documentation page, the one page the API
serves, may load and run Swagger UI and nothing else. The 500 that Starlette sends from outside the
middleware carries them too (test_problems.py)."""

import base64
import hashlib
import re

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

pytestmark = pytest.mark.anyio

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
"""As the README lists them, written out here so that weakening one fails the test."""


@pytest.mark.parametrize(
    ("method", "path", "status_code"),
    [
        ("GET", "/health", 200),
        ("GET", "/openapi.json", 200),
        ("GET", "/nowhere", 404),
        ("GET", "/users/me", 401),
        ("POST", "/auth/login", 422),
        ("DELETE", "/auth/login", 405),
    ],
)
async def test_every_response_carries_the_security_headers(
    anonymous_client: AsyncClient, method: str, path: str, status_code: int
) -> None:
    response = await anonymous_client.request(method, path)

    assert response.status_code == status_code
    assert {name: response.headers.get(name) for name in SECURITY_HEADERS} == SECURITY_HEADERS


async def test_the_documentation_page_may_load_and_run_swagger_ui_and_nothing_else(
    anonymous_client: AsyncClient,
) -> None:
    """The page loads exactly these scripts, stylesheet and icon, all within its policy, which is
    the one the README describes: a FastAPI release that changes them fails here before it breaks
    the page."""
    swagger_ui = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/"
    favicon = "https://fastapi.tiangolo.com/img/favicon.png"

    response = await anonymous_client.get("/docs")

    assert response.status_code == 200
    page = response.text
    assert re.findall(r"<(?:script|link)\b[^>]*>", page) == [
        f'<link type="text/css" rel="stylesheet" href="{swagger_ui}swagger-ui.css">',
        f'<link rel="shortcut icon" href="{favicon}">',
        f'<script src="{swagger_ui}swagger-ui-bundle.js">',
        "<script>",
    ]
    (inline_script,) = re.findall(r"<script>(.*?)</script>", page, re.DOTALL)
    assert response.headers["Content-Security-Policy"] == (
        "default-src 'none';"
        f" script-src {swagger_ui} {_hash(inline_script)};"
        f" style-src {swagger_ui} 'unsafe-inline';"
        f" img-src data: {favicon};"
        " connect-src 'self';"
        " frame-ancestors 'none'"
    )
    others = {
        name: value for name, value in SECURITY_HEADERS.items() if name != "Content-Security-Policy"
    }
    assert {name: response.headers.get(name) for name in others} == others


async def test_the_documentation_page_answers_head_like_get(anonymous_client: AsyncClient) -> None:
    page = await anonymous_client.get("/docs")
    head = await anonymous_client.head("/docs")

    assert head.status_code == page.status_code == 200
    assert head.headers["Content-Security-Policy"] == page.headers["Content-Security-Policy"]


@pytest.mark.parametrize(
    ("root_path", "path", "schema"),
    [("/api", "/api/docs", "/api/openapi.json"), ("/", "/docs", "/openapi.json")],
)
async def test_the_documentation_page_behind_a_path_prefix_asks_for_the_schema_under_it(
    app: FastAPI, root_path: str, path: str, schema: str
) -> None:
    """Served under a prefix by a proxy, the page asks for the schema under that prefix, and its
    policy allows the script that says so."""
    transport = ASGITransport(app=app, root_path=root_path)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(path)

    (inline_script,) = re.findall(r"<script>(.*?)</script>", response.text, re.DOTALL)
    assert f"url: '{schema}'" in inline_script
    assert _hash(inline_script) in response.headers["Content-Security-Policy"]


@pytest.mark.parametrize("path", ["/redoc", "/docs/oauth2-redirect"])
async def test_no_other_page_is_served(anonymous_client: AsyncClient, path: str) -> None:
    assert (await anonymous_client.get(path)).status_code == 404


def _hash(script: str) -> str:
    return f"'sha256-{base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()}'"
