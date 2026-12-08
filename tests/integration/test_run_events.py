"""GET /runs/{id}/events: replay, Last-Event-ID, following live, and who may follow a run.

The exit criterion of Phase 4's event stream: every run ends with its stop reason, in the
stream, even when the events themselves were lost.
"""

import asyncio
import json
import threading
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from redis import Redis

from app.events import RunEvents, stream_key
from app.main import create_app
from app.redis_client import create_redis
from db.engine import create_engine
from db.seed import seed_id
from db.session import create_session_factory
from services.carrier import CarrierClient
from services.runs import RUNS_STREAM
from tests.support import (
    FakeEmbedder,
    ScriptedModel,
    function_call_item,
    integration_settings,
    message_item,
    query_as_tenant,
    response_body,
    seed_test_database,
)
from worker.worker import Timing, Worker

pytestmark = [pytest.mark.integration, pytest.mark.security]

PASSWORD = "run-events-test-password"
ALPHA = seed_id("alpha-market")
ASHA = ("alpha-market", "asha")
RAVI = ("alpha-market", "ravi")
MEERA = ("alpha-market", "meera")  # support
BETA_MEERA = ("beta-bazaar", "meera")
SETTINGS = integration_settings()
TOKENS: dict[tuple[str, str], str] = {}


@pytest.fixture(scope="module", autouse=True)
def seeded_test_database() -> None:
    seed_test_database(PASSWORD)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(create_app(SETTINGS)) as client:
        yield client


@pytest.fixture
def redis() -> Iterator[Redis]:
    redis = Redis.from_url(SETTINGS.redis_url.get_secret_value(), decode_responses=True)
    try:
        yield redis
    finally:
        redis.close()


def bearer(client: TestClient, who: tuple[str, str], **extra: str) -> dict[str, str]:
    if who not in TOKENS:
        slug, handle = who
        response = client.post(
            "/auth/login",
            json={"tenant_slug": slug, "email": f"{handle}@example.com", "password": PASSWORD},
        )
        TOKENS[who] = response.json()["access_token"]
    return {"Authorization": f"Bearer {TOKENS[who]}", **extra}


def asked(client: TestClient, question: str = "Where is ORD-1001?") -> str:
    """Asha asks a question; the run is queued. Returns its id."""
    conversation = client.post("/conversations", headers=bearer(client, ASHA)).json()["id"]
    response = client.post(
        f"/conversations/{conversation}/messages",
        headers=bearer(client, ASHA),
        json={"content": question},
    )
    return str(response.json()["run_id"])


def publish(run_id: str, event: str, **data: Any) -> None:
    async def main() -> None:
        redis = create_redis(SETTINGS)
        try:
            await RunEvents(redis, uuid.UUID(run_id)).publish(event, **data)
        finally:
            await redis.aclose()

    asyncio.run(main())


def end(run_id: str, status: str = "completed", reason: str = "final_answer") -> None:
    """The run's row says it ended, as the ledger would leave it."""
    query_as_tenant(
        ALPHA,
        "UPDATE agent_runs SET status = CAST(:status AS varchar), stop_reason = :reason,"
        " error_code = CASE WHEN CAST(:status AS varchar) = 'failed' THEN 'RATE_LIMITED' END"
        " WHERE id = :id RETURNING id",
        status=status,
        reason=reason,
        id=uuid.UUID(run_id),
    )


def follow(client: TestClient, run_id: str, **headers: str) -> list[dict[str, Any]]:
    """The whole stream, until the server ends it, as parsed events and comments."""
    received: list[dict[str, Any]] = []
    with client.stream(
        "GET", f"/runs/{run_id}/events", headers=bearer(client, ASHA, **headers)
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-store"
        for block in response.read().decode().split("\n\n"):
            if block.startswith(":"):
                received.append({"comment": block})
            elif block:
                fields = dict(line.split(": ", 1) for line in block.split("\n"))
                received.append(fields | {"data": json.loads(fields["data"])})
    return received


def test_a_finished_run_is_replayed_in_order_and_ends_with_its_stop_reason(
    client: TestClient,
) -> None:
    run_id = asked(client)
    publish(run_id, "run.started")
    publish(run_id, "llm.started")
    publish(run_id, "run.completed", status="completed", stop_reason="final_answer")
    publish(run_id, "llm.started")  # after the end: never sent
    end(run_id)

    received = follow(client, run_id)

    assert [e["event"] for e in received] == ["run.started", "llm.started", "run.completed"]
    assert received[-1]["data"] == {
        "run_id": run_id,
        "status": "completed",
        "stop_reason": "final_answer",
    }
    ids = [e["id"] for e in received]
    assert ids == sorted(ids, key=lambda i: tuple(map(int, i.split("-"))))  # stream order


def test_a_reconnecting_client_gets_only_what_it_missed(client: TestClient) -> None:
    run_id = asked(client)
    for event in ("run.started", "llm.started", "llm.completed"):
        publish(run_id, event)
    publish(run_id, "run.completed", status="completed", stop_reason="final_answer")
    end(run_id)
    seen = follow(client, run_id)[1]["id"]  # it saw up to llm.started

    received = follow(client, run_id, **{"Last-Event-ID": seen})

    assert [e["event"] for e in received] == ["llm.completed", "run.completed"]


@pytest.mark.parametrize(
    ("status", "reason", "event"),
    [("completed", "deadline", "run.completed"), ("failed", "error", "run.failed")],
)
def test_a_run_whose_events_were_lost_still_ends_with_its_stop_reason(
    client: TestClient, redis: Redis, status: str, reason: str, event: str
) -> None:
    run_id = asked(client)
    publish(run_id, "run.started")
    redis.delete(stream_key(uuid.UUID(run_id)))  # e.g. Redis was flushed
    end(run_id, status, reason)

    received = follow(client, run_id)

    last = received[-1]
    assert last["event"] == event
    assert "id" not in last  # made from the row, not the stream
    assert (last["data"]["status"], last["data"]["stop_reason"]) == (status, reason)
    if status == "failed":
        assert last["data"]["error_code"] == "RATE_LIMITED"


def test_a_live_run_is_followed_as_it_goes(client: TestClient) -> None:
    run_id = asked(client)
    publish(run_id, "run.started")

    def worker_later() -> None:  # after one idle round of the stream (2 s)
        threading.Event().wait(2.5)
        publish(run_id, "llm.started")
        publish(run_id, "run.completed", status="completed", stop_reason="final_answer")
        end(run_id)

    thread = threading.Thread(target=worker_later)
    thread.start()
    received = follow(client, run_id)
    thread.join()

    assert [e.get("event", e.get("comment")) for e in received] == [
        "run.started",
        ": keep-alive",  # nothing new for a while: the connection stays open
        "llm.started",
        "run.completed",
    ]


@pytest.mark.parametrize(
    ("viewer", "status"),
    [
        pytest.param(ASHA, 200, id="owner"),
        pytest.param(MEERA, 200, id="support"),
        pytest.param(RAVI, 404, id="another-buyer"),
        pytest.param(BETA_MEERA, 404, id="another-tenants-support"),
    ],
)
def test_a_run_is_followed_by_its_owner_and_support_only(
    client: TestClient, viewer: tuple[str, str], status: int
) -> None:
    run_id = asked(client)
    publish(run_id, "run.completed", status="completed", stop_reason="final_answer")
    end(run_id)
    with client.stream("GET", f"/runs/{run_id}/events", headers=bearer(client, viewer)) as r:
        r.read()
        assert r.status_code == status
        if status == 404:
            assert r.json()["error"]["message"] == "Run not found."


def test_a_run_from_question_to_answer_ends_with_its_stop_reason_in_the_stream(
    client: TestClient, redis: Redis
) -> None:
    redis.delete(RUNS_STREAM)  # the earlier tests' jobs: this worker takes only this run
    run_id = asked(client, "Where is ORD-1001? Email me.")
    model = ScriptedModel(
        response_body(
            function_call_item("get_order", {"order_number": "ORD-1001"}, "c1"),
            function_call_item(
                "send_email",
                {"to": "asha@example.com", "subject": "ORD-1001", "body": "Delivered."},
                "c2",
            ),
        ),
        response_body(message_item("It was delivered on 22 November; I've emailed you.")),
    )

    async def work() -> None:
        engine = create_engine(SETTINGS)
        redis = create_redis(SETTINGS)
        try:
            async with httpx.AsyncClient() as http:
                worker = Worker(
                    name="w1",
                    redis=redis,
                    sessions=create_session_factory(engine),
                    model_for=lambda _: model,
                    embedder=FakeEmbedder(),
                    carrier=CarrierClient(http),
                    timing=Timing(block_ms=100),
                )
                await worker.setup()
                assert await worker.poll() == 1
        finally:
            await redis.delete(RUNS_STREAM)
            await redis.aclose()
            await engine.dispose()

    asyncio.run(work())
    received = follow(client, run_id)

    assert [e["event"] for e in received] == [
        "run.started",
        "llm.started",
        "llm.completed",
        "tool.started",  # get_order, a read
        "tool.completed",
        "tool.started",  # send_email, a write
        "tool.completed",
        "llm.started",
        "llm.completed",
        "run.completed",
    ]
    assert received[-1]["data"]["stop_reason"] == "final_answer"
    # Progress only: no arguments, no results, no answer in any event.
    text = json.dumps([e["data"] for e in received])
    for private in ("asha@example.com", "Delivered", "22 November", "ORD-1001"):
        assert private not in text


def test_a_runs_stream_is_kept_for_a_day_and_trimmed(redis: Redis) -> None:
    run_id = str(uuid.uuid4())
    key = stream_key(uuid.UUID(run_id))

    async def flood() -> None:
        client = create_redis(SETTINGS)
        try:
            events = RunEvents(client, uuid.UUID(run_id))
            for _ in range(1_500):
                await events.publish("llm.started")
        finally:
            await client.aclose()

    asyncio.run(flood())
    try:
        assert 23 * 3600 < redis.ttl(key) <= 24 * 3600
        assert 1_000 <= redis.xlen(key) <= 1_100  # trimmed in whole blocks, roughly
    finally:
        redis.delete(key)
