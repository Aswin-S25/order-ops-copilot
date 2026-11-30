"""The carrier client's retries, timeouts and validation, over a fake transport (no network)."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from db.models import ShipmentStatus
from mock_carrier.app import MockCarrier
from services.carrier import (
    FIRST_BACKOFF,
    LONGEST_WAIT,
    MAX_ATTEMPTS,
    TIMEOUT,
    CarrierClient,
    CarrierError,
    CarrierStatus,
    Tracking,
    carrier_http,
)
from services.shipments import SHIPMENT_STATUS, delivery_time

NUMBER = "MXA1B2C3D4E5"
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
GOOD = {
    "tracking_number": NUMBER,
    "status": "IN_TRANSIT",
    "eta": "2026-12-03T18:00:00+05:30",
    "events": [
        {"occurred_at": "2026-11-30T10:00:00Z", "code": "PICKED_UP", "location": "Jaipur"},
    ],
    "carrier_internal_field": "ignored",
}

Reply = httpx.Response | Exception


class Carrier:
    """A scripted carrier: one reply per request, in order; every request is recorded."""

    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []
        self.waits: list[float] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)  # recorded, not slept: the tests stay instant

    def track(self, number: str = NUMBER) -> Tracking | None:
        async def run() -> Tracking | None:
            http = carrier_http("http://carrier.test", httpx.MockTransport(self.handle))
            async with http:
                client = CarrierClient(http, sleep=self.sleep, jitter=lambda: 1.0)
                return await client.track(number)

        return asyncio.run(run())


def ok(body: Any = GOOD) -> httpx.Response:
    return httpx.Response(200, json=body)


def failed(code: str, carrier: Carrier) -> None:
    with pytest.raises(CarrierError) as error:
        carrier.track()
    assert error.value.code == code


def test_the_agreed_retry_values() -> None:
    assert (MAX_ATTEMPTS, FIRST_BACKOFF, LONGEST_WAIT) == (3, 0.25, 2.0)
    assert (TIMEOUT.connect, TIMEOUT.read) == (1.0, 2.0)


def test_a_good_answer_is_parsed_and_unknown_fields_are_ignored() -> None:
    carrier = Carrier(ok())
    tracking = carrier.track()

    assert tracking is not None
    assert (tracking.status, tracking.eta) == (
        CarrierStatus.IN_TRANSIT,
        datetime(2026, 12, 3, 12, 30, tzinfo=UTC),
    )
    assert [(e.code, e.location, e.description) for e in tracking.events] == [
        (CarrierStatus.PICKED_UP, "Jaipur", None)
    ]
    [request] = carrier.requests
    assert (request.method, request.url.path) == ("GET", f"/v1/tracking/{NUMBER}")


def test_an_unknown_tracking_number_is_none_and_not_retried() -> None:
    carrier = Carrier(httpx.Response(404))
    assert carrier.track() is None
    assert len(carrier.requests) == 1


@pytest.mark.parametrize(
    "first",
    [
        pytest.param(httpx.Response(503), id="503"),
        pytest.param(httpx.Response(429), id="429"),
        pytest.param(httpx.ConnectError("refused"), id="connect-error"),
        pytest.param(httpx.ReadTimeout("slow"), id="timeout"),
    ],
)
def test_a_passing_failure_is_retried(first: Reply) -> None:
    carrier = Carrier(first, ok())
    assert carrier.track() is not None
    assert (len(carrier.requests), carrier.waits) == (2, [FIRST_BACKOFF])


def test_retries_wait_longer_each_time_then_give_up() -> None:
    carrier = Carrier(*[httpx.Response(503)] * 3)
    failed("UNAVAILABLE", carrier)
    # Three attempts in all, and no wait after the last one.
    assert (len(carrier.requests), carrier.waits) == (3, [0.25, 0.5])


def test_a_carrier_that_keeps_timing_out_is_reported_as_a_timeout() -> None:
    failed("TIMEOUT", Carrier(*[httpx.ReadTimeout("slow")] * 3))


def test_the_wait_is_random_up_to_the_backoff() -> None:
    # Full jitter: retries from many clients spread out instead of arriving together.
    carrier = Carrier(httpx.Response(503), ok())

    async def run() -> None:
        http = carrier_http("http://carrier.test", httpx.MockTransport(carrier.handle))
        async with http:
            await CarrierClient(http, sleep=carrier.sleep, jitter=lambda: 0.4).track(NUMBER)

    asyncio.run(run())
    assert carrier.waits == [pytest.approx(0.4 * FIRST_BACKOFF)]


@pytest.mark.parametrize(
    ("header", "wait"),
    [
        pytest.param("1", 1.0, id="seconds"),
        pytest.param("120", LONGEST_WAIT, id="capped"),
        pytest.param("Wed, 02 Dec 2026 09:00:00 GMT", FIRST_BACKOFF, id="http-date-ignored"),
    ],
)
def test_retry_after_is_honoured_up_to_a_cap(header: str, wait: float) -> None:
    carrier = Carrier(httpx.Response(429, headers={"Retry-After": header}), ok())
    carrier.track()
    assert carrier.waits == [wait]


@pytest.mark.parametrize("status", [400, 401, 403, 409])
def test_a_refusal_is_not_retried(status: int) -> None:
    carrier = Carrier(httpx.Response(status))
    failed("REJECTED", carrier)
    assert len(carrier.requests) == 1


def changed(**fields: Any) -> dict[str, Any]:
    return {**GOOD, **fields}


def event(**fields: Any) -> dict[str, Any]:
    return {"occurred_at": "2026-11-30T10:00:00Z", "code": "PICKED_UP", **fields}


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(changed(status="TELEPORTED"), id="unknown-status"),
        pytest.param(changed(tracking_number="MXOTHER00001"), id="another-parcel"),
        pytest.param(changed(eta="2026-12-03T18:00:00"), id="naive-time"),
        pytest.param(changed(events=[event(code="ABDUCTED")]), id="unknown-event-code"),
        pytest.param(changed(events=[event(description="x" * 1001)]), id="long-description"),
        pytest.param(changed(events=[event(location="x" * 201)]), id="long-location"),
        pytest.param(changed(events=[event()] * 201), id="too-many-events"),
        pytest.param("not an object", id="not-an-object"),
    ],
)
def test_a_malformed_answer_is_rejected_whole_and_not_retried(body: Any) -> None:
    carrier = Carrier(ok(body))
    failed("BAD_RESPONSE", carrier)
    assert len(carrier.requests) == 1


def test_invalid_json_is_a_bad_response() -> None:
    failed("BAD_RESPONSE", Carrier(httpx.Response(200, content=b"{not json")))


@pytest.mark.parametrize("number", ["../admin", "MX 123456", "mx1234567", "MX1", "A" * 33])
def test_only_a_tracking_number_ever_reaches_the_url(number: str) -> None:
    carrier = Carrier()
    with pytest.raises(ValueError):
        carrier.track(number)
    assert carrier.requests == []


def test_every_carrier_status_has_a_shipment_status() -> None:
    assert set(SHIPMENT_STATUS) == set(CarrierStatus)
    assert SHIPMENT_STATUS[CarrierStatus.EXCEPTION] == ShipmentStatus.IN_TRANSIT


DELIVERED, IN_TRANSIT, RETURNED = (
    ShipmentStatus.DELIVERED,
    ShipmentStatus.IN_TRANSIT,
    ShipmentStatus.RETURNED,
)
HOUR = timedelta(hours=1)


@pytest.mark.parametrize(
    ("shipments", "expected"),
    [
        pytest.param([(DELIVERED, NOW)], NOW, id="one-delivered"),
        pytest.param([(DELIVERED, NOW - HOUR), (DELIVERED, NOW)], NOW, id="split-the-last"),
        pytest.param([(DELIVERED, NOW), (IN_TRANSIT, None)], None, id="split-one-on-the-way"),
        # Delivered once, then sent back: that parcel is not with the buyer.
        pytest.param([(DELIVERED, NOW), (RETURNED, NOW - HOUR)], None, id="split-one-returned"),
        pytest.param([(DELIVERED, None)], None, id="delivered-without-a-time"),
        pytest.param([], None, id="no-shipments"),
    ],
)
def test_an_order_arrives_when_its_last_shipment_does(
    shipments: list[tuple[ShipmentStatus, datetime | None]], expected: datetime | None
) -> None:
    assert delivery_time(shipments) == expected


def mock_carrier_answers(setup: Callable[[MockCarrier], None]) -> httpx.Response:
    carrier = MockCarrier()
    setup(carrier)

    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=carrier.app())
        async with httpx.AsyncClient(transport=transport, base_url="http://carrier") as http:
            return await http.get(f"/v1/tracking/{NUMBER}")

    return asyncio.run(run())


def test_the_mock_carrier_serves_its_records_exactly() -> None:
    response = mock_carrier_answers(lambda c: c.records.update({NUMBER: GOOD}))
    assert (response.status_code, response.json()) == (200, GOOD)


@pytest.mark.parametrize(
    ("setup", "status"),
    [
        pytest.param(lambda c: None, 404, id="unknown"),
        pytest.param(lambda c: setattr(c, "down", True), 503, id="down"),
    ],
)
def test_the_mock_carrier_can_be_unknown_or_down(
    setup: Callable[[MockCarrier], None], status: int
) -> None:
    assert mock_carrier_answers(setup).status_code == status
