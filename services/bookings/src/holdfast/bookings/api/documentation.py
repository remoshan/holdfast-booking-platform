"""The interactive API documentation at /docs, the only HTML page that the API serves.

It is FastAPI's Swagger UI page, which loads Swagger UI's files from a CDN and starts it with an
inline script. The page's content security policy lets it run only those files and that script,
which the policy identifies by its hash.
"""

import base64
import hashlib
import re

from fastapi import APIRouter, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse

# Must match the URLs in FastAPI's page: Swagger UI's script and stylesheet, and the favicon.
SWAGGER_UI = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/"
FAVICON = "https://fastapi.tiangolo.com/img/favicon.png"

router = APIRouter(include_in_schema=False)


# Also handles HEAD, like FastAPI's own documentation routes.
@router.api_route("/docs", methods=["GET", "HEAD"])
async def show_documentation(request: Request) -> HTMLResponse:
    root_path = request.scope.get("root_path", "").rstrip("/")
    page = get_swagger_ui_html(
        openapi_url=root_path + request.app.openapi_url, title=f"{request.app.title} - Swagger UI"
    )
    page.headers["Content-Security-Policy"] = _content_security_policy(bytes(page.body))
    return page


def _content_security_policy(page: bytes) -> str:
    """Return a policy that allows only what the page needs.

    Swagger UI adds inline styles and `data:` images as it renders, and sends requests to the API.
    """
    inline_scripts = re.findall(rb"<script>(.*?)</script>", page, re.DOTALL)
    hashes = " ".join(_sha256_source(script) for script in inline_scripts)
    return (
        "default-src 'none';"
        f" script-src {SWAGGER_UI} {hashes};"
        f" style-src {SWAGGER_UI} 'unsafe-inline';"
        f" img-src data: {FAVICON};"
        " connect-src 'self';"
        " frame-ancestors 'none'"
    )


def _sha256_source(script: bytes) -> str:
    return f"'sha256-{base64.b64encode(hashlib.sha256(script).digest()).decode()}'"
