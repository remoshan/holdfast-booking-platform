"""The interactive documentation at /docs, the one page the API serves: FastAPI's Swagger UI page,
which loads Swagger UI from a CDN and starts it with an inline script. Its content security policy
lets it run exactly those: Swagger UI's own files, and that one script, by its hash."""

import base64
import hashlib
import re

from fastapi import APIRouter, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse

SWAGGER_UI = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/"
"""Where FastAPI's page loads Swagger UI's script and stylesheet from."""
FAVICON = "https://fastapi.tiangolo.com/img/favicon.png"

router = APIRouter(include_in_schema=False)


# Answers HEAD too, as FastAPI's own pages do, /openapi.json among them.
@router.api_route("/docs", methods=["GET", "HEAD"])
async def show_documentation(request: Request) -> HTMLResponse:
    root_path = request.scope.get("root_path", "").rstrip("/")
    page = get_swagger_ui_html(
        openapi_url=root_path + request.app.openapi_url, title=f"{request.app.title} - Swagger UI"
    )
    page.headers["Content-Security-Policy"] = _policy(bytes(page.body))
    return page


def _policy(page: bytes) -> str:
    """Swagger UI's files and the page's inline script, the styles and icons that Swagger UI adds
    as it renders, FastAPI's favicon, and requests to the API itself."""
    inline_scripts = re.findall(rb"<script>(.*?)</script>", page, re.DOTALL)
    hashes = " ".join(_hash(script) for script in inline_scripts)
    return (
        "default-src 'none';"
        f" script-src {SWAGGER_UI} {hashes};"
        f" style-src {SWAGGER_UI} 'unsafe-inline';"
        f" img-src data: {FAVICON};"
        " connect-src 'self';"
        " frame-ancestors 'none'"
    )


def _hash(script: bytes) -> str:
    return f"'sha256-{base64.b64encode(hashlib.sha256(script).digest()).decode()}'"
