"""Run events without a database: the SSE format, a run's last event, and a Redis outage."""

import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from redis.asyncio import Redis
from structlog.testing import capture_logs

from app.auth import AuthContext, issue_access_token
from app.events import RunEvents, ending, sse, stream_key
from app.main import create_app
from db.models import RunStatus, StopReason, UserRole
from tests.support import make_settings

RUN = uuid.UUID(int=7)


def test_an_event_is_its_id_name_and_one_line_of_data() -> None:
    assert sse("tool.completed", '{"ok":true}', "1732190000000-0") == (
        'id: 1732190000000-0\nevent: tool.completed\ndata: {"ok":true}\n\n'
    )
    # One made from the run's row has no id: the client keeps its last real one.
    assert sse("run.completed", "{}") == "event: run.completed\ndata: {}\n\n"


@pytest.mark.parametrize(
    ("status", "reason", "code", "event"),
    [
        (RunStatus.COMPLETED, StopReason.FINAL_ANSWER, None, "run.completed"),
        (RunStatus.COMPLETED, StopReason.DEADLINE, None, "run.completed"),
        (RunStatus.CANCELLED, StopReason.CANCELLED, None, "run.completed"),
        (RunStatus.FAILED, StopReason.ERROR, "RATE_LIMITED", "run.failed"),
    ],
)
def test_a_run_ends_with_its_status_and_stop_reason(
    status: RunStatus, reason: StopReason, code: str | None, event: str
) -> None:
    name, data = ending(RUN, status, reason, code)
    expected: dict[str, str | None] = {
        "run_id": str(RUN),
        "status": status.value,
        "stop_reason": reason.value,
    }
    if status is RunStatus.FAILED:
        expected["error_code"] = code
    assert (name, json.loads(json.dumps(data))) == (event, expected)


def test_a_redis_outage_loses_the_event_not_the_run() -> None:
    async def main() -> None:
        redis = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=1)
        try:
            await RunEvents(redis, RUN).publish("tool.started", call_id="c1", tool="get_order")
        finally:
            await redis.aclose()

    with capture_logs() as logs:
        asyncio.run(main())  # no exception
    [lost] = [log for log in logs if log["event"] == "event_lost"]
    assert (lost["run_id"], lost["lost"], lost["error"]) == (
        str(RUN),
        "tool.started",
        "ConnectionError",
    )


def test_each_run_has_its_own_stream() -> None:
    assert stream_key(RUN) == f"run:{RUN}:events"


SETTINGS = make_settings()
BUYER = AuthContext.for_user(uuid.UUID(int=1), uuid.UUID(int=2), UserRole.BUYER)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(create_app(SETTINGS)) as client:
        yield client


@pytest.mark.parametrize("last_id", ["", "abc", "1-", "-1", "1-2-3", "1" * 21 + "-0", "1-0 x"])
def test_a_malformed_last_event_id_is_refused(client: TestClient, last_id: str) -> None:
    token = issue_access_token(BUYER, secret=SETTINGS.jwt_secret, ttl=timedelta(minutes=5))
    response = client.get(
        f"/runs/{RUN}/events",
        headers={"Authorization": f"Bearer {token}", "Last-Event-ID": last_id},
    )
    assert response.status_code == 422
    assert [e["loc"] for e in response.json()["error"]["details"]] == [["header", "Last-Event-ID"]]
