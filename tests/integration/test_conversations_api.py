"""Conversations and runs over HTTP: a message starts one queued run, once, for its owner only."""

import asyncio
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import ANY

import pytest
from fastapi.testclient import TestClient
from redis import Redis
from structlog.testing import capture_logs

from agent.loop import LoopState
from agent.prompts import CONFIG_VERSION
from app.auth import AuthContext
from app.main import create_app
from db.engine import create_engine
from db.models import Message, MessageRole, RunStatus, StopReason, UserRole
from db.seed import seed_id
from db.session import create_session_factory, tenant_session
from services import conversations
from services.conversations import RUN_DEADLINE
from services.runs import RUNS_STREAM
from tests.support import (
    insert_rows,
    integration_settings,
    query_as_tenant,
    run_rows,
    seed_test_database,
)

pytestmark = [pytest.mark.integration, pytest.mark.security]

PASSWORD = "conversations-test-password"
ALPHA, BETA = seed_id("alpha-market"), seed_id("beta-bazaar")
ASHA = ("alpha-market", "asha")
RAVI = ("alpha-market", "ravi")
MEERA = ("alpha-market", "meera")  # support
BETA_ASHA = ("beta-bazaar", "asha")
BETA_MEERA = ("beta-bazaar", "meera")  # support, another tenant
SETTINGS = integration_settings()
QUESTION = "Where is my order ORD-1001?"

Who = tuple[str, str]


@pytest.fixture(scope="module", autouse=True)
def seeded_test_database() -> None:
    seed_test_database(PASSWORD)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(create_app(SETTINGS)) as client:
        yield client


@pytest.fixture
def jobs() -> Iterator[Callable[[], list[dict[str, str]]]]:
    """The jobs queued during this test, oldest first."""
    redis = Redis.from_url(SETTINGS.redis_url.get_secret_value(), decode_responses=True)
    redis.delete(RUNS_STREAM)
    try:
        yield lambda: [fields for _, fields in redis.xrange(RUNS_STREAM)]
    finally:
        redis.delete(RUNS_STREAM)
        redis.close()


TOKENS: dict[Who, str] = {}


def bearer(client: TestClient, who: Who, **extra: str) -> dict[str, str]:
    if who not in TOKENS:
        slug, handle = who
        response = client.post(
            "/auth/login",
            json={"tenant_slug": slug, "email": f"{handle}@example.com", "password": PASSWORD},
        )
        TOKENS[who] = response.json()["access_token"]
    return {"Authorization": f"Bearer {TOKENS[who]}", **extra}


def new_conversation(client: TestClient, who: Who) -> str:
    response = client.post("/conversations", headers=bearer(client, who))
    assert response.status_code == 201
    return str(response.json()["id"])


def post(
    client: TestClient, who: Who, conversation_id: str, content: str, key: str | None = None
) -> Any:
    extra = {"Idempotency-Key": key} if key is not None else {}
    return client.post(
        f"/conversations/{conversation_id}/messages",
        headers=bearer(client, who, **extra),
        json={"content": content},
    )


def runs_in(tenant_id: uuid.UUID, conversation_id: str) -> list[Any]:
    return query_as_tenant(
        tenant_id,
        "SELECT * FROM agent_runs WHERE conversation_id = :id",
        id=uuid.UUID(conversation_id),
    )


def answer_rows(
    conversation_id: str, run_id: str, content: str, created_at: datetime | None = None
) -> list[tuple[type[Any], dict[str, Any]]]:
    """The run's answer, as the ledger stores it when the run ends."""
    answer = {
        "conversation_id": uuid.UUID(conversation_id),
        "role": MessageRole.ASSISTANT,
        "content": content,
        "run_id": uuid.UUID(run_id),
    }
    return [(Message, answer | ({"created_at": created_at} if created_at else {}))]


def test_a_message_starts_a_queued_run_and_tells_a_worker(
    client: TestClient, jobs: Callable[[], list[dict[str, str]]]
) -> None:
    before = datetime.now(UTC)
    conversation_id = new_conversation(client, ASHA)
    response = post(client, ASHA, conversation_id, f"  {QUESTION}\n")
    after = datetime.now(UTC)

    assert response.status_code == 202
    assert "Idempotent-Replayed" not in response.headers
    run_id = response.json()["run_id"]
    [run] = runs_in(ALPHA, conversation_id)
    assert str(run.id) == run_id
    assert (run.status, run.route, run.stop_reason) == ("queued", "agent", None)
    assert run.principal_user_id == seed_id("alpha-market", "user", "asha")
    assert (run.model, run.config_version) == (SETTINGS.openai_model, CONFIG_VERSION)
    assert run.client_request_key is None
    assert before + RUN_DEADLINE <= run.deadline_at <= after + RUN_DEADLINE
    # Everything a worker needs to start: the question, trimmed, as the loop's first state.
    assert run.checkpoint == LoopState.start(QUESTION).model_dump(mode="json")
    assert (run.checkpoint_seq, run.lease_owner, run.started_at) == (0, None, None)
    assert jobs() == [{"tenant_id": str(ALPHA), "run_id": run_id}]
    [(created_at, updated_at)] = query_as_tenant(
        ALPHA,
        "SELECT created_at, updated_at FROM conversations WHERE id = :id",
        id=uuid.UUID(conversation_id),
    )
    assert updated_at > created_at  # its latest activity

    messages = client.get(
        f"/conversations/{conversation_id}/messages", headers=bearer(client, ASHA)
    )
    assert messages.json() == {
        "conversation_id": conversation_id,
        "messages": [
            {"id": ANY, "role": "user", "content": QUESTION, "run_id": run_id, "created_at": ANY}
        ],
    }
    shown = client.get(f"/runs/{run_id}", headers=bearer(client, ASHA)).json()
    assert shown == {
        "id": run_id,
        "conversation_id": conversation_id,
        "status": "queued",
        "route": "agent",
        "stop_reason": None,
        "error_code": None,
        "model": SETTINGS.openai_model,
        "usage": {"iterations": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd_micros": 0},
        "created_at": ANY,
        "started_at": None,
        "finished_at": None,
        "deadline_at": ANY,
    }
    assert datetime.fromisoformat(shown["deadline_at"]) == run.deadline_at


def test_a_retried_message_returns_the_run_it_started(
    client: TestClient, jobs: Callable[[], list[dict[str, str]]]
) -> None:
    conversation_id = new_conversation(client, ASHA)
    key = "k" * 128  # the longest a key may be
    first = post(client, ASHA, conversation_id, QUESTION, key)
    again = post(client, ASHA, conversation_id, QUESTION, key)
    answer = answer_rows(conversation_id, first.json()["run_id"], "Delivered on 22 November.")
    insert_rows(ALPHA, answer)
    after_the_answer = post(client, ASHA, conversation_id, QUESTION, key)

    assert (first.status_code, again.status_code, after_the_answer.status_code) == (202,) * 3
    assert again.json() == after_the_answer.json() == first.json()
    assert again.headers["Idempotent-Replayed"] == "true"
    assert after_the_answer.headers["Idempotent-Replayed"] == "true"
    [run] = runs_in(ALPHA, conversation_id)
    assert run.client_request_key == key
    messages = client.get(
        f"/conversations/{conversation_id}/messages", headers=bearer(client, ASHA)
    )
    assert [m["role"] for m in messages.json()["messages"]] == ["user", "assistant"]
    assert jobs() == [{"tenant_id": str(ALPHA), "run_id": first.json()["run_id"]}]


def test_a_key_reused_for_another_message_is_refused(
    client: TestClient, jobs: Callable[[], list[dict[str, str]]]
) -> None:
    conversation_id, elsewhere = new_conversation(client, ASHA), new_conversation(client, ASHA)
    assert post(client, ASHA, conversation_id, QUESTION, "reused").status_code == 202

    for refused in (
        post(client, ASHA, conversation_id, "Cancel my order instead.", "reused"),
        post(client, ASHA, elsewhere, QUESTION, "reused"),
    ):
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert len(runs_in(ALPHA, conversation_id)) == 1
    assert runs_in(ALPHA, elsewhere) == []
    assert len(jobs()) == 1


def test_each_user_has_their_own_keys(
    client: TestClient, jobs: Callable[[], list[dict[str, str]]]
) -> None:
    asha_conversation, ravi_conversation = (
        new_conversation(client, ASHA),
        new_conversation(client, RAVI),
    )
    asha = post(client, ASHA, asha_conversation, QUESTION, "shared-key")
    ravi = post(client, RAVI, ravi_conversation, QUESTION, "shared-key")

    assert (asha.status_code, ravi.status_code) == (202, 202)
    assert "Idempotent-Replayed" not in ravi.headers
    assert ravi.json()["run_id"] != asha.json()["run_id"]
    # and each one's retry still finds their own run
    assert post(client, ASHA, asha_conversation, QUESTION, "shared-key").json() == asha.json()
    assert post(client, RAVI, ravi_conversation, QUESTION, "shared-key").json() == ravi.json()
    assert len(jobs()) == 2


def test_retries_at_the_same_moment_start_one_run(client: TestClient) -> None:
    conversation_id = uuid.UUID(new_conversation(client, ASHA))
    asha = AuthContext.for_user(seed_id("alpha-market", "user", "asha"), ALPHA, UserRole.BUYER)

    async def main() -> list[conversations.Posted | None]:
        engine = create_engine(SETTINGS)
        sessions = create_session_factory(engine)

        async def attempt() -> conversations.Posted | None:
            async with tenant_session(sessions, ALPHA) as session:
                return await conversations.post_message(
                    session,
                    asha,
                    conversation_id,
                    QUESTION,
                    key="double-click",
                    model="test-model",
                    now=datetime.now(UTC),
                )

        try:
            return await asyncio.gather(*(attempt() for _ in range(8)))
        finally:
            await engine.dispose()

    posted = [p for p in asyncio.run(main()) if p is not None]
    assert len(posted) == 8
    assert len({p.run_id for p in posted}) == 1
    assert sorted(p.replayed for p in posted) == [False] + [True] * 7
    assert len(runs_in(ALPHA, str(conversation_id))) == 1


@pytest.mark.parametrize(
    "intruder",
    [
        pytest.param(RAVI, id="another-buyer"),
        pytest.param(MEERA, id="support"),  # staff do not read people's conversations
        pytest.param(BETA_ASHA, id="another-tenant"),
    ],
)
def test_only_the_owner_can_use_a_conversation(
    client: TestClient, jobs: Callable[[], list[dict[str, str]]], intruder: Who
) -> None:
    conversation_id, key = new_conversation(client, ASHA), str(uuid.uuid4())
    assert post(client, ASHA, conversation_id, QUESTION, key).status_code == 202

    for response in (
        post(client, intruder, conversation_id, QUESTION, key),  # even the owner's own key
        post(client, intruder, conversation_id, QUESTION),
        client.get(f"/conversations/{conversation_id}/messages", headers=bearer(client, intruder)),
    ):
        assert response.status_code == 404
        assert response.json()["error"]["message"] == "Conversation not found."
    assert len(runs_in(ALPHA, conversation_id)) == 1
    assert len(jobs()) == 1


def test_an_unknown_conversation_is_not_found(client: TestClient) -> None:
    unknown = str(uuid.uuid4())
    assert post(client, ASHA, unknown, QUESTION).status_code == 404
    response = client.get(f"/conversations/{unknown}/messages", headers=bearer(client, ASHA))
    assert response.status_code == 404


@pytest.mark.parametrize(
    ("viewer", "status"),
    [
        pytest.param(ASHA, 200, id="owner"),
        pytest.param(MEERA, 200, id="support"),
        pytest.param(RAVI, 404, id="another-buyer"),
        pytest.param(BETA_MEERA, 404, id="another-tenants-support"),
    ],
)
def test_a_run_is_seen_by_its_owner_and_support(
    client: TestClient, jobs: Callable[[], list[dict[str, str]]], viewer: Who, status: int
) -> None:
    run_id = post(client, ASHA, new_conversation(client, ASHA), QUESTION).json()["run_id"]
    response = client.get(f"/runs/{run_id}", headers=bearer(client, viewer))
    assert response.status_code == status
    if status == 404:
        assert response.json()["error"]["message"] == "Run not found."
    else:
        assert response.json()["id"] == run_id


def test_an_unknown_run_is_not_found(client: TestClient) -> None:
    response = client.get(f"/runs/{uuid.uuid4()}", headers=bearer(client, MEERA))
    assert response.status_code == 404


@pytest.mark.parametrize(
    ("cost_known", "cost_shown"),
    [
        pytest.param(True, 2_307, id="priced"),
        pytest.param(False, None, id="unpriced"),
        pytest.param(None, 2_307, id="no-checkpoint"),  # nothing recorded an unknown price
    ],
)
def test_a_finished_run_shows_why_it_stopped_and_what_it_used(
    client: TestClient, cost_known: bool | None, cost_shown: int | None
) -> None:
    run_id, rows = run_rows("alpha-market", "asha", finished=True)
    state = LoopState.start(QUESTION).model_copy(update={"cost_known": cost_known})
    finished_at = datetime.now(UTC)
    rows[1][1].update(
        status=RunStatus.FAILED,
        stop_reason=StopReason.ERROR,
        error_code="RATE_LIMITED",
        iteration=4,
        tokens_in=5_426,
        tokens_out=763,
        cost_usd_micros=2_307,
        checkpoint=state.model_dump(mode="json") if cost_known is not None else None,
        started_at=finished_at - timedelta(seconds=9),
        finished_at=finished_at,
    )
    insert_rows(ALPHA, rows)

    shown = client.get(f"/runs/{run_id}", headers=bearer(client, ASHA)).json()
    assert (shown["status"], shown["stop_reason"], shown["error_code"]) == (
        "failed",
        "error",
        "RATE_LIMITED",
    )
    assert shown["usage"] == {
        "iterations": 4,
        "tokens_in": 5_426,
        "tokens_out": 763,
        "cost_usd_micros": cost_shown,
    }
    assert datetime.fromisoformat(shown["finished_at"]) == finished_at
    assert datetime.fromisoformat(shown["started_at"]) == finished_at - timedelta(seconds=9)


def test_messages_come_in_the_order_they_were_written(client: TestClient) -> None:
    conversation_id = new_conversation(client, ASHA)
    first = post(client, ASHA, conversation_id, QUESTION).json()["run_id"]
    second = post(client, ASHA, conversation_id, "And ORD-1002?").json()["run_id"]
    url = f"/conversations/{conversation_id}/messages"
    asked = [
        datetime.fromisoformat(m["created_at"])
        for m in client.get(url, headers=bearer(client, ASHA)).json()["messages"]
    ]
    # The first run answers after the second question was stored, timed between the two.
    between = asked[0] + (asked[1] - asked[0]) / 2
    insert_rows(ALPHA, answer_rows(conversation_id, first, "Delivered.", created_at=between))

    messages = client.get(url, headers=bearer(client, ASHA)).json()["messages"]
    assert [(m["role"], m["content"], m["run_id"]) for m in messages] == [
        ("user", QUESTION, first),
        ("assistant", "Delivered.", first),
        ("user", "And ORD-1002?", second),
    ]


def test_a_message_is_kept_when_the_queue_is_down() -> None:
    # Nothing listens on port 1: every XADD fails at once.
    settings = integration_settings(redis_url="redis://127.0.0.1:1/0")
    with TestClient(create_app(settings)) as client, capture_logs() as logs:
        conversation_id = new_conversation(client, ASHA)
        response = post(client, ASHA, conversation_id, QUESTION)

    assert response.status_code == 202
    [run] = runs_in(ALPHA, conversation_id)
    assert (str(run.id), run.status) == (response.json()["run_id"], "queued")
    # Left for the reconciler (Step 4.6), which queues stale runs again from Postgres.
    [failed] = [log for log in logs if log["event"] == "enqueue_failed"]
    assert failed["run_id"] == response.json()["run_id"]
