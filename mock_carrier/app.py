"""A stand-in for the carrier's tracking API, so the real client is exercised over HTTP.

It knows nothing about our database: it serves whatever records it is given, exactly as
given, which is how tests hand it untrusted or surprising data.
"""

from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse


class MockCarrier:
    """Tracking records by tracking number, plus an off switch for outage tests."""

    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.down = False
        self.requests = 0

    def app(self) -> FastAPI:
        app = FastAPI(title="Mock carrier", docs_url=None, redoc_url=None, openapi_url=None)

        @app.get("/v1/tracking/{tracking_number}")
        async def track(tracking_number: str) -> JSONResponse:
            self.requests += 1
            if self.down:
                return JSONResponse({"error": "unavailable"}, status_code=503)
            record = self.records.get(tracking_number)
            if record is None:
                return JSONResponse({"error": "not_found"}, status_code=404)
            return JSONResponse(record)

        return app
