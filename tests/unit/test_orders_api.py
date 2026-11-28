"""GET /orders input handling: rejected before any database work."""

import base64
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.auth import AuthContext, issue_access_token
from app.main import create_app
from app.orders_api import decode_cursor, encode_cursor
from db.models import UserRole
from services.orders import OrderPosition
from tests.support import make_settings

SETTINGS = make_settings()


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    context = AuthContext.for_user(uuid.UUID(int=2), uuid.UUID(int=1), UserRole.BUYER)
    token = issue_access_token(context, secret=SETTINGS.jwt_secret, ttl=timedelta(minutes=5))
    with TestClient(create_app(SETTINGS)) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        yield client


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def test_a_cursor_round_trips_to_the_same_position() -> None:
    position = OrderPosition(
        placed_at=datetime(2026, 11, 28, 9, 30, 0, 123456, UTC), order_id=uuid.uuid4()
    )
    assert decode_cursor(encode_cursor(position)) == position


@pytest.mark.parametrize(
    "cursor",
    [
        pytest.param("%%%", id="not-base64"),
        pytest.param(b64("not json"), id="not-json"),
        pytest.param(b64('"a string"'), id="not-a-pair"),
        pytest.param(b64("[1, 2]"), id="wrong-types"),
        pytest.param(b64(f'["2026-11-28T09:30:00", "{uuid.uuid4()}"]'), id="naive-time"),
        pytest.param(b64('["2026-11-28T09:30:00+00:00", "not-a-uuid"]'), id="bad-id"),
    ],
)
def test_a_malformed_cursor_is_a_validation_error(client: TestClient, cursor: str) -> None:
    response = client.get("/orders", params={"cursor": cursor})
    assert response.status_code == 422
    assert {**response.json()["error"], "request_id": None} == {
        "code": "VALIDATION_ERROR",
        "message": "Invalid cursor.",
        "request_id": None,
    }


@pytest.mark.parametrize("limit", ["0", "51", "ten"])
def test_the_page_size_is_bounded(client: TestClient, limit: str) -> None:
    response = client.get("/orders", params={"limit": limit})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
