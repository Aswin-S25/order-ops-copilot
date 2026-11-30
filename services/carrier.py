"""Client for the carrier's tracking API. Everything it returns is untrusted data.

Reads only: a tracking lookup changes nothing at the carrier, so it is safe to retry.
Retries are bounded, back off with jitter and honour Retry-After up to a cap.
"""

import asyncio
import random
import re
from collections.abc import Awaitable, Callable
from enum import StrEnum

import httpx
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

MAX_ATTEMPTS = 3
FIRST_BACKOFF = 0.25  # seconds before the first retry; doubled each time, with full jitter
LONGEST_WAIT = 2.0  # seconds; also caps how long a carrier's Retry-After can hold us
TIMEOUT = httpx.Timeout(2.0, connect=1.0)
RETRYABLE = frozenset({429, 500, 502, 503, 504})
TRACKING_NUMBER = re.compile(r"[A-Z0-9]{6,32}")  # it goes into a URL path


class CarrierStatus(StrEnum):
    LABEL_CREATED = "LABEL_CREATED"
    PICKED_UP = "PICKED_UP"
    IN_TRANSIT = "IN_TRANSIT"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    EXCEPTION = "EXCEPTION"
    LOST = "LOST"
    RETURNED = "RETURNED"


class CarrierEvent(BaseModel):
    occurred_at: AwareDatetime
    code: CarrierStatus
    location: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=1000)  # UNTRUSTED text


class Tracking(BaseModel):
    """The carrier's answer. Unknown fields are ignored; anything malformed rejects it all."""

    tracking_number: str
    status: CarrierStatus
    eta: AwareDatetime | None = None
    events: list[CarrierEvent] = Field(default_factory=list, max_length=200)


class CarrierError(Exception):
    """No usable answer: UNAVAILABLE, TIMEOUT, REJECTED or BAD_RESPONSE."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def carrier_http(
    base_url: str, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=base_url, timeout=TIMEOUT, transport=transport)


def backoff(attempt: int, jitter: float) -> float:
    """Full jitter: a random wait up to 0.25 s, 0.5 s, 1 s…, never more than LONGEST_WAIT."""
    return jitter * min(FIRST_BACKOFF * 2 ** (attempt - 1), LONGEST_WAIT)


def retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After", "")
    # Seconds only; the HTTP-date form falls back to our own backoff.
    return min(float(value), LONGEST_WAIT) if value.isdigit() else None


class CarrierClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self.http = http
        self.sleep = sleep
        self.jitter = jitter

    async def track(self, tracking_number: str) -> Tracking | None:
        """The shipment's tracking, or None if the carrier does not know the number."""
        if not TRACKING_NUMBER.fullmatch(tracking_number):
            raise ValueError("not a tracking number")
        attempt = 0
        while True:
            attempt += 1
            wait: float | None = None
            try:
                response = await self.http.get(f"/v1/tracking/{tracking_number}")
            except httpx.TimeoutException:
                failure = "TIMEOUT"
            except httpx.TransportError:
                failure = "UNAVAILABLE"
            else:
                if response.status_code == 404:
                    return None
                if response.is_success:
                    return parse(response, tracking_number)
                if response.status_code not in RETRYABLE:
                    raise CarrierError("REJECTED")  # retrying will not change the answer
                failure, wait = "UNAVAILABLE", retry_after(response)
            if attempt == MAX_ATTEMPTS:
                raise CarrierError(failure)
            await self.sleep(wait if wait is not None else backoff(attempt, self.jitter()))


def parse(response: httpx.Response, tracking_number: str) -> Tracking:
    try:
        tracking = Tracking.model_validate_json(response.content)
    except ValidationError:
        raise CarrierError("BAD_RESPONSE") from None  # never echo the carrier's content
    if tracking.tracking_number != tracking_number:
        raise CarrierError("BAD_RESPONSE")
    return tracking
