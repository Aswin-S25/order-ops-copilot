"""The demo page (ADR-0013): three static files, no build step, no business logic.

Public: the page holds no data until its user logs in, through the API like any client.
"""

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

STATIC = Path(__file__).parent / "static"

# Only this server's own files, and nothing inline: a script injected into the page would not
# run, and a form could not be submitted anywhere (the page sends everything with fetch()).
CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "connect-src 'self'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ]
)
HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",  # always check for a newer page after a deploy
}

router = APIRouter(include_in_schema=False)


def static(name: str, media_type: str) -> FileResponse:
    return FileResponse(STATIC / name, media_type=media_type, headers=HEADERS)


@router.get("/")
async def page() -> FileResponse:
    return static("index.html", "text/html; charset=utf-8")


@router.get("/app.js")
async def script() -> FileResponse:
    return static("app.js", "text/javascript; charset=utf-8")


@router.get("/app.css")
async def stylesheet() -> FileResponse:
    return static("app.css", "text/css; charset=utf-8")
