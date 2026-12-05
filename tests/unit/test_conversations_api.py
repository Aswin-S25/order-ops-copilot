"""POST /conversations/{id}/messages: what is refused before anything is stored."""

import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.auth import AuthContext, issue_access_token
from app.main import create_app
from db.models import UserRole
from tests.support import make_settings

SETTINGS = make_settings()
BUYER = AuthContext.for_user(uuid.UUID(int=1), uuid.UUID(int=2), UserRole.BUYER)
URL = f"/conversations/{uuid.UUID(int=3)}/messages"


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    # No database or Redis behind it: a request that got past validation would fail loudly.
    with TestClient(create_app(SETTINGS)) as client:
        yield client


def headers(**extra: str | bytes) -> dict[str, str | bytes]:
    token = issue_access_token(BUYER, secret=SETTINGS.jwt_secret, ttl=timedelta(minutes=5))
    return {"Authorization": f"Bearer {token}", **extra}


def invalid_fields(response: Any) -> list[list[str]]:
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    return [error["loc"] for error in response.json()["error"]["details"]]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"content": ""}, id="empty"),
        pytest.param({"content": " \n\t "}, id="only-whitespace"),
        pytest.param({"content": "x" * 4001}, id="too-long"),
        pytest.param({"content": 42}, id="not-text"),
        pytest.param({}, id="missing"),
    ],
)
def test_a_message_needs_some_text(client: TestClient, body: dict[str, Any]) -> None:
    assert invalid_fields(client.post(URL, headers=headers(), json=body)) == [["body", "content"]]


def test_unknown_fields_are_refused(client: TestClient) -> None:
    # e.g. a client trying to choose the model or the user the run acts for
    body = {"content": "Where is my order?", "principal_user_id": str(uuid.UUID(int=9))}
    assert invalid_fields(client.post(URL, headers=headers(), json=body)) == [
        ["body", "principal_user_id"]
    ]


@pytest.mark.parametrize(
    "key",
    [
        pytest.param("", id="empty"),
        pytest.param("has space", id="space"),
        pytest.param("k" * 129, id="too-long"),
        pytest.param("ключ".encode(), id="not-ascii"),  # sent as UTF-8 bytes
    ],
)
def test_a_malformed_idempotency_key_is_refused(client: TestClient, key: str | bytes) -> None:
    response = client.post(
        URL,
        headers=headers(**{"Idempotency-Key": key}),
        json={"content": "Where is my order?"},
    )
    assert invalid_fields(response) == [["header", "Idempotency-Key"]]


def test_a_conversation_id_must_be_a_uuid(client: TestClient) -> None:
    response = client.get("/conversations/42/messages", headers=headers())
    assert invalid_fields(response) == [["path", "conversation_id"]]
