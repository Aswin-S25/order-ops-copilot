"""The run ledger on the test database: steps, checkpoints, the final status, and resuming."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.ledger import RunLedger, RunUnavailable, latency_ms
from agent.loop import FALLBACK_ANSWER, AgentLoop, LoopState, ModelStep, ToolStep
from app.auth import AuthContext
from db.engine import create_engine
from db.models import StopReason, UserRole
from db.seed import seed_id
from db.session import create_session_factory, tenant_session
from mock_carrier.app import MockCarrier
from services.carrier import CarrierClient
from services.keys import idempotency_key
from tests.support import (
    FakeEmbedder,
    ScriptedModel,
    add_run,
    function_call_item,
    insert_rows,
    integration_settings,
    message_item,
    query_as_tenant,
    response_body,
    run_rows,
    seed_test_database,
)
from tools.catalog import REGISTRY
from tools.registry import ToolContext

pytestmark = pytest.mark.integration

ALPHA = "alpha-market"
TENANT = seed_id(ALPHA)
ASHA = AuthContext.for_user(seed_id(ALPHA, "user", "asha"), TENANT, UserRole.BUYER)
QUESTION = "Where is ORD-1001?"
EMAIL = {"to": "asha@example.com", "subject": "ORD-1001", "body": "It was delivered."}


@pytest.fixture(autouse=True)
def seeded_test_database() -> None:
    seed_test_database("run-ledger-test-password")


class WorkerKilled(Exception):
    pass


class KilledBeforeKeeping(RunLedger):
    """The worker dies after a call ran, before its step is stored."""

    async def tool_called(self, step: ToolStep) -> None:
        raise WorkerKilled


class KilledAfterKeeping(RunLedger):
    """The worker dies after a call's step is stored, before the state is."""

    async def tool_called(self, step: ToolStep) -> None:
        await super().tool_called(step)
        raise WorkerKilled


async def no_wait(_: float) -> None:
    pass


def resume(
    run_id: uuid.UUID,
    model: ScriptedModel,
    *,
    ledger: type[RunLedger] = RunLedger,
    tenant_id: uuid.UUID = TENANT,
) -> LoopState:
    """Open the stored run, as a worker would, and advance it until it stops."""

    async def main() -> LoopState:
        engine = create_engine(integration_settings())
        http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=MockCarrier().app()), base_url="http://carrier"
        )
        try:
            sessions = create_session_factory(engine)
            opened = await ledger.open(sessions, tenant_id, run_id)
            context = ToolContext(
                auth=ASHA,
                sessions=sessions,
                run_id=run_id,
                call_id="",
                now=datetime.now(UTC),
                embedder=FakeEmbedder(),
                carrier=CarrierClient(http, sleep=no_wait),
            )
            loop = AgentLoop(
                model, REGISTRY, context, deadline=opened.deadline, ledger=opened.ledger
            )
            return await loop.run(opened.state)
        finally:
            await http.aclose()
            await engine.dispose()

    return asyncio.run(main())


def end_with(run_id: uuid.UUID, reason: StopReason) -> None:
    """Store a stopped state for the run directly, without the loop."""

    async def main() -> None:
        engine = create_engine(integration_settings())
        try:
            opened = await RunLedger.open(create_session_factory(engine), TENANT, run_id)
            stopped = opened.state.model_copy(update={"stop_reason": reason, "answer": "Bye."})
            await opened.ledger.checkpoint(stopped, None)
        finally:
            await engine.dispose()

    asyncio.run(main())


def steps_of(run_id: uuid.UUID) -> list[Any]:
    return query_as_tenant(
        TENANT, "SELECT * FROM agent_steps WHERE run_id = :run_id ORDER BY seq", run_id=run_id
    )


def run_of(run_id: uuid.UUID) -> Any:
    [run] = query_as_tenant(TENANT, "SELECT * FROM agent_runs WHERE id = :run_id", run_id=run_id)
    return run


def test_a_run_is_kept_step_by_step_and_ends_with_its_status() -> None:
    run_id = add_run(ALPHA, "asha", question=QUESTION)
    asked = response_body(
        function_call_item("get_order", {"order_number": "ORD-1001"}, "c1"),
        input_tokens=300,
        output_tokens=30,
    )
    answered = response_body(message_item("It was delivered."), input_tokens=400, output_tokens=40)
    model = ScriptedModel(asked, answered, model="gpt-5-mini")

    state = resume(run_id, model)

    steps = steps_of(run_id)
    assert [(s.seq, s.kind, s.status, s.tool_name) for s in steps] == [
        (1, "llm_call", "succeeded", None),
        (2, "tool_call", "succeeded", "get_order"),
        (3, "llm_call", "succeeded", None),
    ]
    first, call, last = steps
    assert (first.output_items, last.output_items) == (asked["output"], answered["output"])
    assert first.usage == {
        "input_tokens": 300,
        "cached_tokens": 0,
        "output_tokens": 30,
        "reasoning_tokens": 0,
        "cost_usd_micros": 135,  # 300 x 0.25 + 30 x 2.00, priced as gpt-5-mini
        "model": "test-model",  # the snapshot that answered, as the response said
    }
    assert (call.call_id, call.args, call.idempotency_key) == (
        "c1",
        {"order_number": "ORD-1001"},
        None,  # a read changes nothing
    )
    for step in steps:
        assert step.started_at <= step.finished_at
        assert step.latency_ms == latency_ms(step.started_at, step.finished_at)
    # The step holds exactly what the model read.
    assert call.result == json.loads(model.requests[1].input_items[-1]["output"])
    run = run_of(run_id)
    assert (run.status, run.stop_reason, run.error_code) == ("completed", "final_answer", None)
    assert (run.iteration, run.tokens_in, run.tokens_out) == (2, 700, 70)
    assert run.cost_usd_micros == 135 + 180
    assert run.checkpoint == state.model_dump(mode="json")
    assert run.checkpoint_seq == 3  # after the first turn, after its call, after the answer
    assert run.finished_at is not None
    [message] = query_as_tenant(
        TENANT, "SELECT role, content FROM messages WHERE run_id = :run_id", run_id=run_id
    )
    assert (message.role, message.content) == ("assistant", "It was delivered.")


@pytest.mark.security
@pytest.mark.parametrize(
    ("killed", "replayed"),
    [(KilledAfterKeeping, False), (KilledBeforeKeeping, True)],
    ids=["after the step was kept", "before the step was kept"],
)
def test_a_killed_worker_is_resumed_without_sending_twice(
    killed: type[RunLedger], replayed: bool
) -> None:
    run_id = add_run(ALPHA, "asha", question="Email me where ORD-1001 is.")
    with pytest.raises(WorkerKilled):
        resume(
            run_id,
            ScriptedModel(response_body(function_call_item("send_email", EMAIL, "c1"))),
            ledger=killed,
        )

    model = ScriptedModel(response_body(message_item("I've emailed you.")))
    state = resume(run_id, model)

    [(emails,)] = query_as_tenant(
        TENANT, "SELECT count(*) FROM email_outbox WHERE run_id = :run_id", run_id=run_id
    )
    assert emails == 1
    # Kept: the stored result is the answer, the tool does not run again. Not kept: it runs
    # again, and the outbox's key hands back the email queued the first time (ADR-0008).
    output = json.loads(model.requests[0].input_items[-1]["output"])
    assert output["result"]["replayed"] is replayed
    tool_steps = [(s.call_id, s.idempotency_key) for s in steps_of(run_id) if s.call_id]
    assert tool_steps == [("c1", idempotency_key(run_id, "c1"))]
    assert state.stop_reason is StopReason.FINAL_ANSWER


def test_a_ledger_that_fell_behind_cannot_overwrite_the_run() -> None:
    run_id = add_run(ALPHA, "asha", question=QUESTION)

    async def main() -> None:
        engine = create_engine(integration_settings())
        try:
            sessions = create_session_factory(engine)
            behind = await RunLedger.open(sessions, TENANT, run_id)
            ahead = await RunLedger.open(sessions, TENANT, run_id)
            await ahead.ledger.checkpoint(ahead.state, None)  # another worker moved it on
            failed = ModelStep(None, "UNAVAILABLE", datetime.now(UTC), datetime.now(UTC))
            with pytest.raises(RunUnavailable):
                await behind.ledger.checkpoint(behind.state, failed)
        finally:
            await engine.dispose()

    asyncio.run(main())

    assert steps_of(run_id) == []  # the refused checkpoint took its step with it
    assert run_of(run_id).checkpoint_seq == 1


async def hold(sessions: async_sessionmaker[AsyncSession], run_id: uuid.UUID, owner: str) -> None:
    """Give the running run a live lease, as a worker's claim would."""
    async with tenant_session(sessions, TENANT) as session:
        await session.execute(
            text(
                "UPDATE agent_runs SET lease_owner = :owner,"
                " lease_expires_at = now() + interval '1 minute' WHERE id = :run_id"
            ),
            {"owner": owner, "run_id": run_id},
        )


@pytest.mark.parametrize("taken_over", [False, True], ids=["still-held", "taken-over"])
def test_only_the_worker_holding_the_lease_can_write(taken_over: bool) -> None:
    run_id = add_run(ALPHA, "asha", question=QUESTION)

    async def main() -> None:
        engine = create_engine(integration_settings())
        try:
            sessions = create_session_factory(engine)
            await hold(sessions, run_id, "w1")
            opened = await RunLedger.open(sessions, TENANT, run_id, owner="w1")
            if taken_over:  # w1's lease ran out and another worker claimed the run
                async with tenant_session(sessions, TENANT) as session:
                    await session.execute(
                        text("UPDATE agent_runs SET lease_owner = 'w2' WHERE id = :run_id"),
                        {"run_id": run_id},
                    )
                with pytest.raises(RunUnavailable):
                    await opened.ledger.checkpoint(opened.state, None)
            else:
                await opened.ledger.checkpoint(opened.state, None)
        finally:
            await engine.dispose()

    asyncio.run(main())

    run = run_of(run_id)
    assert (run.checkpoint_seq, run.lease_owner) == ((0, "w2") if taken_over else (1, "w1"))


def test_a_run_that_ends_gives_up_its_lease() -> None:
    run_id = add_run(ALPHA, "asha", question=QUESTION)

    async def main() -> None:
        engine = create_engine(integration_settings())
        try:
            sessions = create_session_factory(engine)
            await hold(sessions, run_id, "w1")
            opened = await RunLedger.open(sessions, TENANT, run_id, owner="w1")
            stopped = opened.state.model_copy(update={"stop_reason": StopReason.FINAL_ANSWER})
            await opened.ledger.checkpoint(stopped, None)
        finally:
            await engine.dispose()

    asyncio.run(main())

    run = run_of(run_id)
    assert (run.status, run.lease_owner, run.lease_expires_at) == ("completed", None, None)


def test_a_run_cancelled_meanwhile_is_not_written_again() -> None:
    run_id = add_run(ALPHA, "asha", question=QUESTION)

    async def main() -> None:
        engine = create_engine(integration_settings())
        try:
            sessions = create_session_factory(engine)
            opened = await RunLedger.open(sessions, TENANT, run_id)
            async with tenant_session(sessions, TENANT) as session:  # e.g. the user cancelled
                await session.execute(
                    text(
                        "UPDATE agent_runs SET status = 'cancelled', stop_reason = 'cancelled'"
                        " WHERE id = :run_id"
                    ),
                    {"run_id": run_id},
                )
            with pytest.raises(RunUnavailable):
                await opened.ledger.checkpoint(opened.state, None)
        finally:
            await engine.dispose()

    asyncio.run(main())

    assert run_of(run_id).status == "cancelled"


@pytest.mark.parametrize(
    ("finished", "question"), [(True, QUESTION), (False, None)], ids=["finished", "no checkpoint"]
)
def test_only_a_running_run_with_a_checkpoint_can_be_opened(
    finished: bool, question: str | None
) -> None:
    run_id, rows = run_rows(ALPHA, "asha", finished=finished, question=question)
    insert_rows(TENANT, rows)
    with pytest.raises(RunUnavailable):
        resume(run_id, ScriptedModel())


@pytest.mark.security
def test_a_run_cannot_be_opened_under_another_tenant() -> None:
    run_id = add_run(ALPHA, "asha", question=QUESTION)
    with pytest.raises(RunUnavailable):
        resume(run_id, ScriptedModel(), tenant_id=seed_id("beta-bazaar"))


def test_a_failed_model_request_fails_the_run_with_its_code() -> None:
    run_id = add_run(ALPHA, "asha", question=QUESTION)

    resume(run_id, ScriptedModel({"broken": True}))

    [step] = steps_of(run_id)
    assert (step.kind, step.status, step.error_code) == ("llm_call", "failed", "BAD_RESPONSE")
    assert (step.output_items, step.usage) == (None, None)
    run = run_of(run_id)
    assert (run.status, run.stop_reason, run.error_code) == ("failed", "error", "BAD_RESPONSE")
    [(answer,)] = query_as_tenant(
        TENANT, "SELECT content FROM messages WHERE run_id = :run_id", run_id=run_id
    )
    assert answer == FALLBACK_ANSWER


@pytest.mark.parametrize(
    ("reason", "status"),
    [
        (StopReason.FINAL_ANSWER, "completed"),
        (StopReason.MAX_ITERATIONS, "completed"),
        (StopReason.TOKEN_BUDGET, "completed"),
        (StopReason.COST_BUDGET, "completed"),
        (StopReason.DEADLINE, "completed"),
        (StopReason.DUPLICATE_CALLS, "completed"),
        (StopReason.CANCELLED, "cancelled"),
        (StopReason.ERROR, "failed"),
    ],
)
def test_each_stop_reason_ends_the_run_in_its_status(reason: StopReason, status: str) -> None:
    run_id = add_run(ALPHA, "asha", question=QUESTION)
    end_with(run_id, reason)
    run = run_of(run_id)
    assert (run.status, run.stop_reason) == (status, reason.value)


def test_a_made_up_tool_and_broken_arguments_are_still_kept() -> None:
    run_id = add_run(ALPHA, "asha", question=QUESTION)
    made_up = function_call_item("x" * 100, {}, "c1")
    made_up["arguments"] = "{not json"
    not_an_object = function_call_item("get_order", {}, "c2")
    not_an_object["arguments"] = "[1, 2]"
    model = ScriptedModel(response_body(made_up, not_an_object), response_body(message_item("?")))

    resume(run_id, model)

    kept = [(s.tool_name, s.args, s.status, s.error_code) for s in steps_of(run_id) if s.call_id]
    assert kept == [
        ("x" * 64, {"unparsed": "{not json"}, "failed", "UNKNOWN_TOOL"),
        ("get_order", {"unparsed": "[1, 2]"}, "failed", "INVALID_ARGUMENTS"),
    ]
