"""The worker on the test database and Redis database 15: claim, run, acknowledge, resume."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from agent.ledger import fail_run
from agent.llm_gateway import ModelRequest, ModelTurn
from agent.loop import FALLBACK_ANSWER
from app.auth import AuthContext
from app.events import stream_key
from app.redis_client import create_redis
from db.engine import create_engine
from db.models import UserRole
from db.seed import seed_id
from db.session import create_session_factory, tenant_session
from mock_carrier.app import MockCarrier
from services import conversations
from services.carrier import CarrierClient
from services.runs import RUNS_STREAM, enqueue_run
from tests.support import (
    FakeEmbedder,
    ScriptedModel,
    function_call_item,
    integration_settings,
    message_item,
    response_body,
    seed_test_database,
)
from worker import lease
from worker.worker import GROUP, Job, Timing, Worker

pytestmark = pytest.mark.integration

ALPHA = seed_id("alpha-market")
SETTINGS = integration_settings()
QUESTION = "Where is ORD-1001? Email me the answer."
EMAIL = {"to": "asha@example.com", "subject": "ORD-1001", "body": "It was delivered."}
# Short enough for a test: a dead worker's lease runs out in a second.
FAST = Timing(lease=timedelta(seconds=1), heartbeat_seconds=0.2, reclaim_idle_ms=300, block_ms=100)


def buyer(handle: str) -> AuthContext:
    return AuthContext.for_user(seed_id("alpha-market", "user", handle), ALPHA, UserRole.BUYER)


@pytest.fixture(autouse=True)
def seeded_test_database() -> None:
    seed_test_database("worker-test-password")


@dataclass
class World:
    sessions: async_sessionmaker[AsyncSession]
    redis: Any
    http: httpx.AsyncClient

    def worker(self, name: str, model: Callable[[str], Any], timing: Timing = FAST) -> Worker:
        return Worker(
            name=name,
            redis=self.redis,
            sessions=self.sessions,
            model_for=model,
            embedder=FakeEmbedder(),
            carrier=CarrierClient(self.http),
            timing=timing,
        )

    async def post(self, who: str = "asha", question: str = QUESTION) -> uuid.UUID:
        """A message posted and queued, as the API does it."""
        auth = buyer(who)
        async with tenant_session(self.sessions, ALPHA) as session:
            conversation = await conversations.create_conversation(session, auth)
        async with tenant_session(self.sessions, ALPHA) as session:
            posted = await conversations.post_message(
                session,
                auth,
                conversation.id,
                question,
                key=None,
                model="gpt-5-mini",
                now=datetime.now(UTC),
            )
        assert posted is not None
        await enqueue_run(self.redis, ALPHA, posted.run_id)
        return posted.run_id

    async def sql(self, statement: str, **params: Any) -> None:
        async with tenant_session(self.sessions, ALPHA) as session:
            await session.execute(text(statement), params)

    async def rows(self, statement: str, **params: Any) -> list[Any]:
        async with tenant_session(self.sessions, ALPHA) as session:
            return list((await session.execute(text(statement), params)).all())

    async def run_row(self, run_id: uuid.UUID) -> Any:
        [run] = await self.rows("SELECT * FROM agent_runs WHERE id = :id", id=run_id)
        return run

    async def steps(self, run_id: uuid.UUID) -> list[Any]:
        return await self.rows(
            "SELECT * FROM agent_steps WHERE run_id = :id ORDER BY seq", id=run_id
        )

    async def answers(self, run_id: uuid.UUID) -> list[str]:
        rows = await self.rows(
            "SELECT content FROM messages WHERE run_id = :id AND role = 'assistant'", id=run_id
        )
        return [row.content for row in rows]

    async def events(self, run_id: uuid.UUID) -> list[tuple[str, dict[str, Any]]]:
        entries = await self.redis.xrange(stream_key(run_id))
        return [(f[b"event"].decode(), json.loads(f[b"data"])) for _, f in entries]

    async def pending(self) -> int:
        return int((await self.redis.xpending(RUNS_STREAM, GROUP))["pending"])


@asynccontextmanager
async def world() -> AsyncIterator[World]:
    engine = create_engine(SETTINGS)
    redis = create_redis(SETTINGS)
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=MockCarrier().app()), base_url="http://carrier"
    )
    await redis.delete(RUNS_STREAM)
    try:
        yield World(create_session_factory(engine), redis, http)
    finally:
        await redis.delete(RUNS_STREAM)
        await redis.aclose()
        await http.aclose()
        await engine.dispose()


def play(scenario: Callable[[World], Awaitable[None]]) -> None:
    async def main() -> None:
        async with world() as w:
            await scenario(w)

    asyncio.run(main())


def always(model: Any) -> Callable[[str], Any]:
    return lambda _: model


class Gated(ScriptedModel):
    """Each request waits until the test opens the gate."""

    def __init__(self, *bodies: dict[str, Any]) -> None:
        super().__init__(*bodies)
        self.asked = asyncio.Event()
        self.gate = asyncio.Event()

    async def respond(self, request: ModelRequest) -> ModelTurn:
        self.asked.set()
        await self.gate.wait()
        return await super().respond(request)


class Stalls(ScriptedModel):
    """Answers its scripted turns, then never answers again: a worker stuck mid-run."""

    def __init__(self, *bodies: dict[str, Any]) -> None:
        super().__init__(*bodies)
        self.stuck = asyncio.Event()
        self.stopped = asyncio.Event()  # the stuck request was cancelled

    async def respond(self, request: ModelRequest) -> ModelTurn:
        if not self.bodies:
            self.requests.append(request)
            self.stuck.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.stopped.set()
                raise
        return await super().respond(request)


ASKS_FOR_TOOLS = response_body(
    function_call_item("get_order", {"order_number": "ORD-1001"}, "c1"),
    function_call_item("send_email", EMAIL, "c2"),
)
ANSWERS = response_body(message_item("It was delivered, and I've emailed you."))


def test_a_queued_run_is_claimed_run_to_its_end_and_acknowledged() -> None:
    model = ScriptedModel(ASKS_FOR_TOOLS, ANSWERS)
    asked_for: list[str] = []

    def model_for(name: str) -> ScriptedModel:
        asked_for.append(name)
        return model

    async def scenario(w: World) -> None:
        run_id = await w.post()
        worker = w.worker("w1", model_for)
        await worker.setup()
        assert await worker.poll() == 1
        assert await w.pending() == 0  # acknowledged once the run had ended

        run = await w.run_row(run_id)
        assert (run.status, run.stop_reason) == ("completed", "final_answer")
        assert (run.lease_owner, run.lease_expires_at) == (None, None)
        assert run.started_at is not None
        assert asked_for == ["gpt-5-mini"]  # the model pinned on the run, not the setting
        assert [(s.seq, s.kind, s.tool_name, s.status) for s in (await w.steps(run_id))] == [
            (1, "llm_call", None, "succeeded"),
            (2, "tool_call", "get_order", "succeeded"),
            (3, "tool_call", "send_email", "succeeded"),
            (4, "llm_call", None, "succeeded"),
        ]
        assert (await w.answers(run_id)) == ["It was delivered, and I've emailed you."]
        names = [name for name, _ in await w.events(run_id)]
        assert (names[0], names[-1]) == ("run.started", "run.completed")
        assert names.count("tool.completed") == 2

    play(scenario)


@pytest.mark.security
def test_the_tools_act_for_the_runs_principal() -> None:
    # Ravi's run asks for Asha's order: the tool sees Ravi, so the order is not found.
    model = ScriptedModel(
        response_body(function_call_item("get_order", {"order_number": "ORD-1001"}, "c1")),
        response_body(message_item("I can't find that order.")),
    )

    async def scenario(w: World) -> None:
        run_id = await w.post("ravi", "Where is ORD-1001?")
        worker = w.worker("w1", always(model))
        await worker.setup()
        await worker.poll()

        [_, call, _] = await w.steps(run_id)
        assert (call.tool_name, call.status, call.error_code) == (
            "get_order",
            "failed",
            "NOT_FOUND",
        )

    play(scenario)


@pytest.mark.security
def test_a_killed_worker_is_resumed_by_another_without_repeating_a_step() -> None:
    first = Stalls(ASKS_FOR_TOOLS)  # runs the tools, then never answers
    second = ScriptedModel(ANSWERS)

    async def scenario(w: World) -> None:
        run_id = await w.post()
        dying = w.worker("dying", always(first))
        await dying.setup()
        killed = asyncio.create_task(dying.poll())
        await asyncio.wait_for(first.stuck.wait(), timeout=10)
        killed.cancel()  # the process dies: no clean-up, no acknowledgement
        await asyncio.gather(killed, return_exceptions=True)
        await asyncio.wait_for(first.stopped.wait(), timeout=5)  # its run stopped with it
        dead = await w.run_row(run_id)
        assert dead.lease_owner == "dying"
        assert await w.pending() == 1

        rescuer = w.worker("rescuer", always(second))
        for _ in range(100):  # until the dead worker's lease runs out and the job is reclaimed
            await rescuer.poll()
            if (await w.run_row(run_id)).status != "running":
                break
        assert await w.pending() == 0

        run = await w.run_row(run_id)
        assert (run.status, run.stop_reason, run.lease_owner) == (
            "completed",
            "final_answer",
            None,
        )
        assert run.started_at == dead.started_at  # when it first started, not when resumed
        steps = await w.steps(run_id)
        assert [s.seq for s in steps] == [1, 2, 3, 4]  # numbered on, nothing twice
        assert [s.call_id for s in steps if s.call_id] == ["c1", "c2"]
        [(emails,)] = await w.rows(
            "SELECT count(*) FROM email_outbox WHERE run_id = :id", id=run_id
        )
        assert emails == 1
        # The rescuer did not ask the model again for the calls: it carried on from the
        # checkpoint, with both answers already in the items.
        [request] = second.requests
        outputs = [i for i in request.input_items if i.get("type") == "function_call_output"]
        assert [o["call_id"] for o in outputs] == ["c1", "c2"]
        assert (await w.answers(run_id)) == ["It was delivered, and I've emailed you."]

    play(scenario)


def test_a_run_held_by_a_live_worker_is_left_to_it() -> None:
    model = ScriptedModel()

    async def scenario(w: World) -> None:
        run_id = await w.post()
        assert await lease.claim(w.sessions, ALPHA, run_id, "other", timedelta(minutes=5))
        worker = w.worker("w1", always(model))
        await worker.setup()
        await worker.poll()

        assert model.requests == []
        assert (await w.run_row(run_id)).lease_owner == "other"
        assert await w.pending() == 1  # still pending: reclaimed if "other" dies

    play(scenario)


@pytest.mark.parametrize("status", ["completed", "cancelled"])
def test_a_run_that_has_ended_is_acknowledged_without_running(status: str) -> None:
    model = ScriptedModel()

    async def scenario(w: World) -> None:
        run_id = await w.post()
        await w.sql(
            "UPDATE agent_runs SET status = :status, stop_reason = :reason WHERE id = :id",
            status=status,
            reason="final_answer" if status == "completed" else "cancelled",
            id=run_id,
        )
        worker = w.worker("w1", always(model))
        await worker.setup()
        await worker.poll()

        assert model.requests == []
        assert await w.pending() == 0

    play(scenario)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("UPDATE agent_runs SET config_version = '2000-01-01' WHERE id = :id", "CONFIG_CHANGED"),
        (
            "UPDATE users SET is_active = false WHERE id = (SELECT principal_user_id"
            " FROM agent_runs WHERE id = :id)",
            "PRINCIPAL_INACTIVE",
        ),
    ],
    ids=["other-instructions", "deactivated-user"],
)
def test_a_run_that_must_not_go_on_fails_with_its_reason(change: str, code: str) -> None:
    model = ScriptedModel()

    async def scenario(w: World) -> None:
        run_id = await w.post()
        await w.sql(change, id=run_id)
        worker = w.worker("w1", always(model))
        await worker.setup()
        await worker.poll()

        assert model.requests == []
        run = await w.run_row(run_id)
        assert (run.status, run.stop_reason, run.error_code) == ("failed", "error", code)
        assert (run.lease_owner, run.lease_expires_at) == (None, None)
        assert (await w.answers(run_id)) == [FALLBACK_ANSWER]
        assert await w.pending() == 0
        assert (await w.events(run_id))[-1] == (
            "run.failed",
            {"run_id": str(run_id), "status": "failed", "stop_reason": "error", "error_code": code},
        )

    play(scenario)


def test_a_run_that_breaks_the_worker_fails_instead_of_coming_back() -> None:
    # Postgres cannot store \\u0000 in JSONB or text: every attempt to keep this answer fails.
    model = ScriptedModel(response_body(message_item("Delivered.\x00")))

    async def scenario(w: World) -> None:
        run_id = await w.post()
        worker = w.worker("w1", always(model))
        await worker.setup()
        with capture_logs() as logs:
            await worker.poll()

        run = await w.run_row(run_id)
        assert (run.status, run.error_code, run.lease_owner) == ("failed", "WORKER_ERROR", None)
        assert (await w.answers(run_id)) == [FALLBACK_ANSWER]
        assert await w.pending() == 0  # not handed to the next worker to break it again
        last_event, data = (await w.events(run_id))[-1]
        assert (last_event, data["error_code"]) == ("run.failed", "WORKER_ERROR")
        [broke] = [log for log in logs if log["event"] == "run_broke_the_worker"]
        assert "Delivered" not in json.dumps(broke, default=str)  # the type, not the content

    play(scenario)


def test_a_worker_that_lost_its_lease_stops() -> None:
    model = Stalls()  # its first model call never returns

    async def scenario(w: World) -> None:
        run_id = await w.post()
        worker = w.worker("w1", always(model))
        await worker.setup()
        polling = asyncio.create_task(worker.poll())
        await asyncio.wait_for(model.stuck.wait(), timeout=10)
        await w.sql(  # another worker took the run over meanwhile
            "UPDATE agent_runs SET lease_owner = 'usurper',"
            " lease_expires_at = now() + interval '5 minutes' WHERE id = :id",
            id=run_id,
        )
        await asyncio.wait_for(polling, timeout=10)  # the next renewal fails: it gives up

        assert (await w.steps(run_id)) == []
        run = await w.run_row(run_id)
        assert (run.status, run.lease_owner) == ("running", "usurper")
        assert [name for name, _ in await w.events(run_id)] == ["run.started", "llm.started"]
        assert await w.pending() == 1  # the run still needs a worker

    play(scenario)


@pytest.mark.security
def test_a_job_naming_another_tenant_cannot_run_the_run() -> None:
    # The job's tenant_id sets the worker's RLS context. A forged job pairing alpha's run with
    # beta's id finds no such run in beta: nothing runs, and the job is dropped.
    model = ScriptedModel(ANSWERS)

    async def scenario(w: World) -> None:
        run_id = await w.post()  # alpha's run, queued
        await w.redis.delete(RUNS_STREAM)  # only the forged job is left
        beta = seed_id("beta-bazaar")
        await w.redis.xadd(RUNS_STREAM, {"tenant_id": str(beta), "run_id": str(run_id)})
        worker = w.worker("w1", always(model))
        await worker.setup()
        assert await worker.poll() == 1

        assert model.requests == []
        run = await w.run_row(run_id)
        assert (run.status, run.lease_owner, run.started_at) == ("queued", None, None)
        assert await w.steps(run_id) == []
        assert await w.events(run_id) == []
        assert await w.pending() == 0  # dropped; alpha's real job, if any, runs it

    play(scenario)


def test_a_malformed_job_is_dropped() -> None:
    async def scenario(w: World) -> None:
        await w.redis.xadd(RUNS_STREAM, {"run_id": "not-a-uuid"})
        worker = w.worker("w1", always(ScriptedModel()))
        await worker.setup()
        with capture_logs() as logs:
            assert await worker.poll() == 1
        assert await w.pending() == 0
        assert [log["event"] for log in logs] == ["job_malformed"]

    play(scenario)


def test_jobs_queued_before_any_worker_started_are_not_lost() -> None:
    model = ScriptedModel(ANSWERS)

    async def scenario(w: World) -> None:
        run_id = await w.post()  # the stream exists, the group does not yet
        worker = w.worker("w1", always(model))
        await worker.setup()
        await worker.setup()  # a second worker starting: the group already exists
        assert await worker.poll() == 1
        assert (await w.run_row(run_id)).status == "completed"

    play(scenario)


@pytest.mark.parametrize(
    ("status", "expires_in", "claimed"),
    [
        ("queued", None, True),
        ("running", timedelta(seconds=-1), True),  # its worker stopped renewing
        ("running", timedelta(minutes=5), False),  # its worker is alive
        ("awaiting_approval", None, False),
        ("completed", None, False),
    ],
)
def test_only_a_waiting_or_abandoned_run_can_be_claimed(
    status: str, expires_in: timedelta | None, claimed: bool
) -> None:
    async def scenario(w: World) -> None:
        run_id = await w.post()
        if expires_in is not None:
            await w.sql(
                "UPDATE agent_runs SET status = 'running', lease_owner = 'other',"
                " lease_expires_at = now() + :expires_in WHERE id = :id",
                expires_in=expires_in,
                id=run_id,
            )
        elif status != "queued":
            await w.sql(
                "UPDATE agent_runs SET status = :status, stop_reason = :reason WHERE id = :id",
                status=status,
                reason="final_answer" if status == "completed" else None,
                id=run_id,
            )
        before = await w.run_row(run_id)
        assert await lease.claim(w.sessions, ALPHA, run_id, "me", timedelta(seconds=30)) is claimed
        after = await w.run_row(run_id)
        if claimed:
            assert (after.status, after.lease_owner) == ("running", "me")
            assert after.lease_expires_at > datetime.now(UTC) + timedelta(seconds=20)
            assert after.started_at is not None
        else:
            assert (after.status, after.lease_owner) == (before.status, before.lease_owner)

    play(scenario)


def test_a_renewal_extends_only_the_owners_lease() -> None:
    async def scenario(w: World) -> None:
        run_id = await w.post()
        assert await lease.claim(w.sessions, ALPHA, run_id, "me", timedelta(seconds=1))
        assert await lease.renew(w.sessions, ALPHA, run_id, "me", timedelta(minutes=5))
        assert (await w.run_row(run_id)).lease_expires_at > datetime.now(UTC) + timedelta(minutes=4)
        assert not await lease.renew(w.sessions, ALPHA, run_id, "someone-else", timedelta(1))

    play(scenario)


def test_a_run_cancelled_while_it_runs_is_left_cancelled() -> None:
    model = Gated(ANSWERS)
    slow_heartbeat = Timing(lease=timedelta(seconds=30), heartbeat_seconds=5, block_ms=100)

    async def scenario(w: World) -> None:
        run_id = await w.post()
        worker = w.worker("w1", always(model), slow_heartbeat)
        await worker.setup()
        polling = asyncio.create_task(worker.poll())
        await asyncio.wait_for(model.asked.wait(), timeout=10)
        await w.sql(  # e.g. the user cancelled, while the model was answering
            "UPDATE agent_runs SET status = 'cancelled', stop_reason = 'cancelled',"
            " lease_owner = NULL, lease_expires_at = NULL WHERE id = :id",
            id=run_id,
        )
        with capture_logs() as logs:
            model.gate.set()
            await asyncio.wait_for(polling, timeout=10)

        run = await w.run_row(run_id)
        assert (run.status, run.stop_reason, run.checkpoint_seq) == ("cancelled", "cancelled", 0)
        assert await w.steps(run_id) == []  # the answer's step went with the refused checkpoint
        assert await w.answers(run_id) == []
        assert [log["event"] for log in logs] == ["run_moved_on"]  # not an error
        assert await w.pending() == 0

    play(scenario)


def test_only_the_lease_holder_can_fail_a_running_run() -> None:
    async def scenario(w: World) -> None:
        run_id = await w.post()
        assert await lease.claim(w.sessions, ALPHA, run_id, "w2", timedelta(minutes=5))
        # w1 lost the run to w2: its failure must not end w2's run.
        assert not await fail_run(w.sessions, ALPHA, run_id, owner="w1", code="WORKER_ERROR")
        assert (await w.run_row(run_id)).status == "running"
        await w.sql(
            "UPDATE agent_runs SET status = 'completed', stop_reason = 'final_answer',"
            " lease_owner = NULL, lease_expires_at = NULL WHERE id = :id",
            id=run_id,
        )
        # and a run that has ended stays ended, whoever asks
        assert not await fail_run(w.sessions, ALPHA, run_id, owner=None, code="WORKER_ERROR")
        run = await w.run_row(run_id)
        assert (run.status, run.error_code) == ("completed", None)
        assert await w.answers(run_id) == []

    play(scenario)


def test_a_run_that_fails_in_the_loop_ends_its_stream_with_the_code() -> None:
    model = ScriptedModel({"broken": True})

    async def scenario(w: World) -> None:
        run_id = await w.post()
        worker = w.worker("w1", always(model))
        await worker.setup()
        await worker.poll()

        last_event, data = (await w.events(run_id))[-1]
        assert (last_event, data["status"], data["error_code"]) == (
            "run.failed",
            "failed",
            "BAD_RESPONSE",
        )

    play(scenario)


def test_a_worker_that_no_longer_holds_the_run_announces_no_ending() -> None:
    async def scenario(w: World) -> None:
        run_id = await w.post()
        assert await lease.claim(w.sessions, ALPHA, run_id, "w2", timedelta(minutes=5))
        await w.worker("w1", always(ScriptedModel())).fail(Job(ALPHA, run_id), "WORKER_ERROR")

        assert await w.events(run_id) == []  # w2's run goes on: nothing has ended
        assert (await w.run_row(run_id)).status == "running"

    play(scenario)
