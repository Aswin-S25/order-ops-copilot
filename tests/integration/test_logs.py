"""A whole run, question to answer, logs nothing personal and nothing secret.

Phase 4 added logging across the API, the worker, the loop, the ledger and the events. Every
log line of one run is captured, from structlog and from the standard library (httpx), and
searched for what must never appear in a log: the user's words, the answer, what a tool was
given, the password, the token, and the server's secrets.
"""

import asyncio
import json
import logging
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from app.main import create_app
from app.redis_client import create_redis
from db.engine import create_engine
from db.session import create_session_factory
from services.carrier import CarrierClient
from services.runs import RUNS_STREAM
from tests.support import (
    FakeEmbedder,
    ScriptedModel,
    function_call_item,
    integration_settings,
    message_item,
    response_body,
    seed_test_database,
)
from worker.worker import Timing, Worker

pytestmark = [pytest.mark.integration, pytest.mark.security]

PASSWORD = "logs-test-password-5512"
SETTINGS = integration_settings()
QUESTION = "Where is ORD-1001? My door code is QUESTION-MARKER-4417."
EMAIL = {"to": "asha@example.com", "subject": "SUBJECT-MARKER-3390", "body": "BODY-MARKER-2281"}
ANSWER = "It was delivered. ANSWER-MARKER-9921"


def run_with_the_worker() -> None:
    model = ScriptedModel(
        response_body(
            function_call_item("get_order", {"order_number": "ORD-1001"}, "c1"),
            function_call_item("send_email", EMAIL, "c2"),
        ),
        response_body(message_item(ANSWER)),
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


async def clear_the_queue() -> None:
    redis = create_redis(SETTINGS)
    try:
        await redis.delete(RUNS_STREAM)  # the worker below takes this run's job, no other
    finally:
        await redis.aclose()


def test_a_whole_run_logs_nothing_personal_or_secret(caplog: pytest.LogCaptureFixture) -> None:
    seed_test_database(PASSWORD)
    caplog.set_level(logging.DEBUG)
    # The app first: create_app() configures logging, which would replace a capture begun
    # before it, and the test would pass on an empty log.
    app = create_app(SETTINGS)
    with capture_logs() as structured, TestClient(app) as client:
        asyncio.run(clear_the_queue())
        token = client.post(
            "/auth/login",
            json={"tenant_slug": "alpha-market", "email": "asha@example.com", "password": PASSWORD},
        ).json()["access_token"]
        auth = {"Authorization": f"Bearer {token}"}
        conversation = client.post("/conversations", headers=auth).json()["id"]
        run_id = client.post(
            f"/conversations/{conversation}/messages", headers=auth, json={"content": QUESTION}
        ).json()["run_id"]

        run_with_the_worker()

        with client.stream("GET", f"/runs/{run_id}/events", headers=auth) as stream:
            events = stream.read().decode()
        messages = client.get(f"/conversations/{conversation}/messages", headers=auth).json()

    # The run really happened: otherwise an empty log would pass.
    assert "event: run.completed" in events
    assert [m["content"] for m in messages["messages"]] == [QUESTION, ANSWER]
    assert {log["event"] for log in structured} >= {"run_claimed", "run_finished"}

    logged = json.dumps(structured, default=str) + "\n".join(
        record.getMessage() for record in caplog.records
    )
    never: dict[str, Any] = {
        "the question": "QUESTION-MARKER-4417",
        "the answer": "ANSWER-MARKER-9921",
        "an email's subject": "SUBJECT-MARKER-3390",
        "an email's body": "BODY-MARKER-2281",
        "an email address": "asha@example.com",
        "the password": PASSWORD,
        "the access token": token,
        "the JWT secret": SETTINGS.jwt_secret.get_secret_value(),
        "the OpenAI key": SETTINGS.openai_api_key.get_secret_value(),
    }
    leaked = [what for what, value in never.items() if value in logged]
    assert leaked == []
