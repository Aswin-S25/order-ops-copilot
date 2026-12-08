"""The agent loop with a scripted model and small fake tools: no database, no network."""

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from agent.llm_gateway import FunctionCall, Model, ModelRequest, ModelTurn
from agent.loop import (
    FALLBACK_ANSWER,
    AgentLoop,
    Ledger,
    Limits,
    LoopState,
    ModelStep,
    ToolStep,
    fingerprint,
)
from agent.prompts import INSTRUCTIONS
from app.auth import AuthContext, Scope
from db.models import StopReason, UserRole
from tests.support import (
    ScriptedModel,
    function_call_item,
    message_item,
    reasoning_item,
    response_body,
)
from tools.registry import Registry, SideEffect, ToolContext, ToolResult, ToolSpec

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)
BUYER = AuthContext.for_user(uuid.uuid4(), uuid.uuid4(), UserRole.BUYER)
QUESTION = "Where is my order ORD-1001?"
DEFAULT_LIMITS = Limits()


class KeyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str


class Value(BaseModel):
    value: str


class Tools:
    """Fake tools that record what ran, in what order, and how many ran at once."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.times: list[datetime] = []
        self.running = 0
        self.most_at_once = 0

    async def track(self, name: str, key: str) -> Value:
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        self.log.append(f"{name}:{key}")
        await asyncio.sleep(0.02)  # long enough for a second read to start meanwhile
        self.running -= 1
        return Value(value=key.upper())

    async def lookup(self, ctx: ToolContext, args: KeyArgs) -> Value:
        self.times.append(ctx.now)
        return await self.track(f"lookup@{ctx.call_id}", args.key)

    async def note(self, ctx: ToolContext, args: KeyArgs) -> Value:
        return await self.track("note", args.key)

    def registry(self) -> Registry:
        common: dict[str, Any] = {
            "args": KeyArgs,
            "scopes": frozenset({Scope.ORDERS_READ}),
            "timeout_s": 1.0,
        }
        return Registry(
            [
                ToolSpec(
                    name="lookup",
                    description="Look a key up.",
                    fn=self.lookup,
                    side_effect=SideEffect.READ,
                    **common,
                ),
                ToolSpec(
                    name="note",
                    description="Write a note.",
                    fn=self.note,
                    side_effect=SideEffect.WRITE,
                    **common,
                ),
                ToolSpec(
                    name="staff_only",
                    description="Not for buyers.",
                    fn=self.lookup,
                    side_effect=SideEffect.READ,
                    args=KeyArgs,
                    scopes=frozenset({Scope.REFUNDS_APPROVE}),
                    timeout_s=1.0,
                ),
            ]
        )


class Clock:
    """Moved by hand: what the loop sees does not depend on how often it looks."""

    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Moving:
    """A model whose every turn takes `step` on the clock."""

    model: ScriptedModel
    clock: Clock
    step: timedelta

    async def respond(self, request: ModelRequest) -> ModelTurn:
        turn = await self.model.respond(request)
        self.clock.now += self.step
        return turn


class MemoryLedger:
    """Keeps what a ledger would, in memory: the steps, and a copy of every checkpoint."""

    def __init__(self, results: dict[str, ToolResult] | None = None) -> None:
        self.results = dict(results or {})
        self.events: list[str] = []
        self.tool_steps: list[ToolStep] = []
        self.model_steps: list[ModelStep | None] = []  # one per checkpoint
        self.states: list[LoopState] = []
        self.kept: list[dict[str, ToolResult]] = []  # the calls already kept, per checkpoint

    def recorded(self, call_id: str) -> ToolResult | None:
        return self.results.get(call_id)

    async def tool_called(self, step: ToolStep) -> None:
        self.events.append(f"tool {step.call.call_id}")
        self.tool_steps.append(step)
        self.results[step.call.call_id] = step.result

    async def checkpoint(self, state: LoopState, step: ModelStep | None) -> None:
        self.events.append("state after model" if step else "state after calls")
        self.model_steps.append(step)
        self.states.append(state.model_copy(deep=True))
        self.kept.append(dict(self.results))


class MemoryEvents:
    """Keeps what was announced, in order, as (event, data)."""

    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, event: str, **data: Any) -> None:
        self.published.append((event, data))

    def names(self) -> list[str]:
        return [event for event, _ in self.published]


def agent(
    model: Model,
    tools: Tools | None = None,
    *,
    limits: Limits = DEFAULT_LIMITS,
    deadline: datetime = NOW + timedelta(minutes=5),
    clock: Any = lambda: NOW,
    ledger: Ledger | None = None,
    events: MemoryEvents | None = None,
) -> AgentLoop:
    unused: Any = None  # the fake tools need no database, model or carrier
    context = ToolContext(BUYER, unused, uuid.uuid4(), "", NOW, unused, unused)
    return AgentLoop(
        model,
        (tools or Tools()).registry(),
        context,
        deadline=deadline,
        limits=limits,
        ledger=ledger,
        events=events,
        clock=clock,
    )


def run(loop: AgentLoop, state: LoopState | None = None) -> LoopState:
    return asyncio.run(loop.run(state or LoopState.start(QUESTION)))


def call(name: str, key: str, call_id: str) -> dict[str, Any]:
    return function_call_item(name, {"key": key}, call_id)


def answer(text: str = "It is on its way.", **usage: Any) -> dict[str, Any]:
    return response_body(message_item(text), **usage)


def outputs(state: LoopState) -> dict[str, Any]:
    return {
        item["call_id"]: json.loads(item["output"])
        for item in state.input_items
        if item.get("type") == "function_call_output"
    }


def test_a_direct_answer_ends_the_run() -> None:
    model = ScriptedModel(answer("Hello!", input_tokens=50, output_tokens=7))
    state = run(agent(model))

    assert (state.stop_reason, state.answer, state.iterations) == (
        StopReason.FINAL_ANSWER,
        "Hello!",
        1,
    )
    assert (state.tokens_in, state.tokens_out) == (50, 7)
    [request] = model.requests
    assert request.instructions == INSTRUCTIONS
    assert request.input_items == [{"role": "user", "content": QUESTION}]
    assert request.tool_choice == "auto"
    # Offered by scope: a buyer is never shown the staff-only tool (ADR-0005).
    assert [tool["name"] for tool in request.tools] == ["lookup", "note"]


def test_tool_results_go_back_and_the_whole_run_is_replayed() -> None:
    thinking = reasoning_item()
    asked = call("lookup", "ord-1001", "call_1")
    model = ScriptedModel(response_body(thinking, asked), answer("Shipped."))

    state = run(agent(model))

    second = model.requests[1].input_items
    # The user's words, the model's items exactly as returned, then our answer to the call.
    assert second[:3] == [{"role": "user", "content": QUESTION}, thinking, asked]
    assert second[3]["type"] == "function_call_output"
    assert second[3]["call_id"] == "call_1"
    assert json.loads(second[3]["output"]) == {"ok": True, "result": {"value": "ORD-1001"}}
    assert (state.stop_reason, state.answer, state.iterations) == (
        StopReason.FINAL_ANSWER,
        "Shipped.",
        2,
    )
    assert state.pending_calls == []


def test_reads_run_side_by_side_and_writes_one_at_a_time_in_order() -> None:
    tools = Tools()
    turn = response_body(
        call("note", "first", "w1"),
        call("lookup", "a", "r1"),
        call("note", "second", "w2"),
        call("lookup", "b", "r2"),
    )
    state = run(agent(ScriptedModel(turn, answer()), tools))

    assert tools.most_at_once == 2  # the two reads overlapped; the writes never did
    assert tools.log[2:] == ["note:first", "note:second"]  # writes after reads, in order
    assert sorted(tools.log[:2]) == ["lookup@r1:a", "lookup@r2:b"]
    # Every call answered once, in the order the model asked.
    answered = [i["call_id"] for i in state.input_items if i.get("type") == "function_call_output"]
    assert answered == ["w1", "r1", "w2", "r2"]


def test_each_call_runs_with_its_own_call_id() -> None:
    tools = Tools()
    run(agent(ScriptedModel(response_body(call("lookup", "x", "call_9")), answer()), tools))
    assert tools.log == ["lookup@call_9:x"]


def test_each_call_sees_the_time_it_runs() -> None:
    # Refund eligibility depends on `now`: a call made later in the run must see later.
    tools, clock = Tools(), Clock()
    model = ScriptedModel(response_body(call("lookup", "x", "c1")), answer())
    run(agent(Moving(model, clock, timedelta(seconds=30)), tools, clock=clock))
    assert tools.times == [NOW + timedelta(seconds=30)]


def test_a_failed_tool_is_a_result_the_model_sees_not_the_end() -> None:
    turn = response_body(function_call_item("drop_tables", {}, "c1"), call("lookup", "x", "c2"))
    model = ScriptedModel(turn, answer("I could not do the first part."))

    state = run(agent(model))

    assert outputs(state)["c1"]["error"]["code"] == "UNKNOWN_TOOL"
    assert outputs(state)["c2"]["ok"] is True
    assert state.stop_reason is StopReason.FINAL_ANSWER


def tool_turns(count: int) -> list[dict[str, Any]]:
    return [response_body(call("lookup", f"k{i}", f"c{i}")) for i in range(count)]


def test_too_many_turns_end_with_one_answer_and_tools_off() -> None:
    model = ScriptedModel(*tool_turns(3), answer("Here is what I found."))
    state = run(agent(model, limits=Limits(max_iterations=3)))

    assert (state.stop_reason, state.answer, state.iterations) == (
        StopReason.MAX_ITERATIONS,
        "Here is what I found.",
        3,
    )
    assert [request.tool_choice for request in model.requests] == ["auto"] * 3 + ["none"]
    assert len(outputs(state)) == 3  # every call answered before the final turn


def test_the_same_call_again_and_again_is_stopped_without_running_it() -> None:
    tools = Tools()
    same = [response_body(call("lookup", "x", f"c{i}")) for i in range(3)]
    # Spacing and key order differ, the call is still the same.
    same[1]["output"][0]["arguments"] = '{ "key" : "x" }'
    model = ScriptedModel(*same, answer("I keep getting the same result."))

    state = run(agent(model, tools, limits=Limits(max_identical_calls=2)))

    assert state.stop_reason is StopReason.DUPLICATE_CALLS
    assert state.answer == "I keep getting the same result."
    assert tools.log == ["lookup@c0:x", "lookup@c1:x"]  # the third was never run
    assert outputs(state)["c2"]["error"]["code"] == "NOT_RUN"
    assert model.requests[-1].tool_choice == "none"


def test_the_token_budget_ends_the_run_with_an_answer() -> None:
    model = ScriptedModel(
        response_body(call("lookup", "x", "c1"), input_tokens=900, output_tokens=100),
        answer("Partial answer."),
    )
    state = run(agent(model, limits=Limits(max_tokens=1000)))

    assert (state.stop_reason, state.answer) == (StopReason.TOKEN_BUDGET, "Partial answer.")
    assert state.tokens_in + state.tokens_out > 1000  # the final turn may go over, once


def test_the_cost_budget_counts_only_known_prices() -> None:
    priced = ScriptedModel(
        response_body(call("lookup", "x", "c1"), input_tokens=4000, output_tokens=0),
        answer("Partial answer."),
        model="gpt-5-mini",  # 4,000 input tokens cost 1,000 micro-USD
    )
    state = run(agent(priced, limits=Limits(max_cost_usd_micros=1000)))
    # 1,000 when the limit was reached, plus the final turn's 65 (100 x 0.25 + 20 x 2.00).
    assert (state.stop_reason, state.cost_usd_micros) == (StopReason.COST_BUDGET, 1_065)

    unpriced = ScriptedModel(
        response_body(call("lookup", "x", "c1"), input_tokens=4000), answer("Done.")
    )
    state = run(agent(unpriced, limits=Limits(max_cost_usd_micros=1000)))
    assert (state.stop_reason, state.cost_known) == (StopReason.FINAL_ANSWER, False)


def test_past_the_deadline_there_is_no_further_model_call() -> None:
    model = ScriptedModel(response_body(call("lookup", "x", "c1")))
    clock, ledger = Clock(), MemoryLedger()
    slow = Moving(model, clock, timedelta(minutes=10))  # the deadline passes during the turn
    state = run(agent(slow, deadline=NOW + timedelta(minutes=5), clock=clock, ledger=ledger))

    assert (state.stop_reason, state.answer) == (StopReason.DEADLINE, FALLBACK_ANSWER)
    assert len(model.requests) == 1
    assert "c1" in outputs(state)  # the pending call was still answered first
    assert ledger.model_steps[-1] is None  # the run ended without asking the model


def test_the_deadline_is_reached_at_its_exact_moment() -> None:
    model = ScriptedModel()
    state = run(agent(model, deadline=NOW, clock=lambda: NOW))
    assert (state.stop_reason, model.requests) == (StopReason.DEADLINE, [])


def test_a_model_failure_ends_the_run_with_its_code() -> None:
    model = ScriptedModel(response_body(call("lookup", "x", "c1")), {"broken": True})
    state = run(agent(model))
    assert (state.stop_reason, state.error_code, state.answer) == (
        StopReason.ERROR,
        "BAD_RESPONSE",
        FALLBACK_ANSWER,
    )


def test_neither_a_call_nor_words_is_an_error() -> None:
    model = ScriptedModel(response_body(reasoning_item(), incomplete="max_output_tokens"))
    state = run(agent(model))
    assert (state.stop_reason, state.error_code) == (StopReason.ERROR, "NO_ANSWER")


def test_a_silent_final_turn_still_leaves_the_user_an_answer() -> None:
    model = ScriptedModel(*tool_turns(1), response_body(reasoning_item()))
    state = run(agent(model, limits=Limits(max_iterations=1)))
    assert (state.stop_reason, state.answer) == (StopReason.MAX_ITERATIONS, FALLBACK_ANSWER)


def test_a_final_turn_that_calls_a_tool_anyway_is_answered_and_ignored() -> None:
    tools = Tools()
    late = response_body(message_item("Here is what I have."), call("lookup", "y", "late"))
    model = ScriptedModel(*tool_turns(1), late)
    state = run(agent(model, tools, limits=Limits(max_iterations=1)))

    assert state.answer == "Here is what I have."
    assert outputs(state)["late"]["error"]["code"] == "NOT_RUN"
    assert tools.log == ["lookup@c0:k0"]


def test_a_failed_final_turn_keeps_its_reason_and_records_the_error() -> None:
    model, ledger = ScriptedModel(*tool_turns(1), {"broken": True}), MemoryLedger()
    state = run(agent(model, limits=Limits(max_iterations=1), ledger=ledger))
    assert (state.stop_reason, state.error_code, state.answer) == (
        StopReason.MAX_ITERATIONS,
        "BAD_RESPONSE",
        FALLBACK_ANSWER,
    )
    last = ledger.model_steps[-1]
    assert last is not None and (last.turn, last.error_code) == (None, "BAD_RESPONSE")


def test_a_resumed_run_answers_its_pending_calls_before_the_next_turn() -> None:
    tools = Tools()
    asked = call("lookup", "x", "c1")
    saved = LoopState(
        input_items=[{"role": "user", "content": QUESTION}, asked],
        pending_calls=[FunctionCall.model_validate(asked)],
        iterations=1,
    )
    model = ScriptedModel(answer("Found it."))

    state = run(agent(model, tools), saved)

    assert tools.log == ["lookup@c1:x"]
    assert model.requests[0].input_items[-1]["call_id"] == "c1"
    assert (state.stop_reason, state.iterations) == (StopReason.FINAL_ANSWER, 2)


def test_the_state_survives_a_round_trip_through_json() -> None:
    model = ScriptedModel(response_body(reasoning_item(), call("lookup", "x", "c1")), answer())
    state = run(agent(model))
    assert LoopState.model_validate_json(state.model_dump_json()) == state


def test_an_infrastructure_fault_in_a_tool_is_raised() -> None:
    tools = Tools()

    async def broken(ctx: ToolContext, args: KeyArgs) -> Value:
        raise ConnectionError("database unreachable")

    tools.lookup = broken  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        run(agent(ScriptedModel(response_body(call("lookup", "x", "c1"))), tools))


@pytest.mark.parametrize(
    "arguments", ['{"key":"x","n":1}', '{"n": 1, "key": "x"}', '{\n  "n":1,"key":"x"}']
)
def test_a_fingerprint_ignores_spacing_and_key_order(arguments: str) -> None:
    same = FunctionCall(call_id="a", name="lookup", arguments=arguments)
    other = FunctionCall(call_id="b", name="lookup", arguments='{"key":"y","n":1}')
    reference = FunctionCall(call_id="c", name="lookup", arguments='{"key":"x","n":1}')
    assert fingerprint(same) == fingerprint(reference) != fingerprint(other)


def test_malformed_arguments_still_have_a_fingerprint() -> None:
    broken = FunctionCall(call_id="a", name="lookup", arguments="{not json")
    assert fingerprint(broken) != fingerprint(broken.model_copy(update={"name": "note"}))


def test_each_step_is_kept_before_the_run_moves_on() -> None:
    bodies = [response_body(call("lookup", "a", "r1"), call("note", "b", "w1")), answer("Done.")]
    ledger = MemoryLedger()

    state = run(agent(ScriptedModel(*bodies), ledger=ledger))

    assert ledger.events == [
        "state after model",
        "tool r1",
        "tool w1",
        "state after calls",
        "state after model",
    ]
    asked, answered, ended = ledger.states
    assert ([c.call_id for c in asked.pending_calls], asked.iterations) == (["r1", "w1"], 1)
    assert (answered.pending_calls, list(outputs(answered))) == ([], ["r1", "w1"])
    assert ended == state
    # The model's turns exactly as returned, and each call with what it may change.
    assert [step.turn.output_items for step in ledger.model_steps if step and step.turn] == [
        body["output"] for body in bodies
    ]
    assert [(step.call.call_id, step.side_effect) for step in ledger.tool_steps] == [
        ("r1", SideEffect.READ),
        ("w1", SideEffect.WRITE),
    ]


def test_a_call_already_kept_is_not_run_again() -> None:
    # The worker died after the call ran and was kept, before the state was: on resume, the
    # kept result is the answer. A write must not happen twice.
    tools = Tools()
    asked = call("note", "x", "w1")
    saved = LoopState(
        input_items=[{"role": "user", "content": QUESTION}, asked],
        pending_calls=[FunctionCall.model_validate(asked)],
        iterations=1,
    )
    kept = ToolResult.success(Value(value="KEPT"))
    ledger, model = MemoryLedger({"w1": kept}), ScriptedModel(answer("Noted."))

    run(agent(model, tools, ledger=ledger), saved)

    assert (tools.log, ledger.tool_steps) == ([], [])
    assert model.requests[0].input_items[-1]["output"] == kept.output()


RESUMABLE = {
    "reads, a write, then an answer": (
        [
            response_body(
                reasoning_item(),
                call("lookup", "a", "r1"),
                call("note", "b", "w1"),
                call("lookup", "c", "r2"),
            ),
            response_body(call("lookup", "d", "r3")),
            answer("Done."),
        ],
        DEFAULT_LIMITS,
    ),
    "a call going round in circles": (
        [*(response_body(call("lookup", "x", f"c{i}")) for i in range(3)), answer("Again.")],
        Limits(max_identical_calls=2),
    ),
    "too many turns": ([*tool_turns(2), answer("So far.")], Limits(max_iterations=2)),
}


@pytest.mark.parametrize("scenario", RESUMABLE)
def test_a_run_resumed_from_any_checkpoint_ends_exactly_as_it_would_have(scenario: str) -> None:
    bodies, limits = RESUMABLE[scenario]
    whole_model, whole = ScriptedModel(*bodies), MemoryLedger()
    final = run(agent(whole_model, limits=limits, ledger=whole))

    for index, saved in enumerate(whole.states):
        asked = sum(step is not None for step in whole.model_steps[: index + 1])
        model, ledger = ScriptedModel(*bodies[asked:]), MemoryLedger(whole.kept[index])

        resumed = run(agent(model, limits=limits, ledger=ledger), saved.model_copy(deep=True))

        assert resumed == final, f"resumed from checkpoint {index}"
        # The model was sent exactly what it would have been sent without the restart...
        assert [r.input_items for r in model.requests] == [
            r.input_items for r in whole_model.requests[asked:]
        ]
        # ...and no call that had been kept ran again.
        assert {step.call.call_id for step in ledger.tool_steps}.isdisjoint(whole.kept[index])


def test_a_failed_model_request_is_kept_with_its_code() -> None:
    ledger = MemoryLedger()
    state = run(agent(ScriptedModel({"broken": True}), ledger=ledger))
    [step] = ledger.model_steps
    assert step is not None and (step.turn, step.error_code) == (None, "BAD_RESPONSE")
    assert ledger.states == [state]


def test_steps_carry_when_they_started_and_finished() -> None:
    tools, clock, ledger = Tools(), Clock(), MemoryLedger()
    second = timedelta(seconds=1)

    async def slow(ctx: ToolContext, args: KeyArgs) -> Value:
        clock.now += second
        return Value(value="X")

    tools.lookup = slow  # type: ignore[method-assign]
    model = ScriptedModel(response_body(call("lookup", "x", "c1")), answer())
    run(agent(Moving(model, clock, 2 * second), tools, clock=clock, ledger=ledger))

    first, _, last = ledger.model_steps
    [tool] = ledger.tool_steps
    assert first is not None and (first.started_at, first.finished_at) == (NOW, NOW + 2 * second)
    assert (tool.started_at, tool.finished_at) == (NOW + 2 * second, NOW + 3 * second)
    assert last is not None and (last.started_at, last.finished_at) == (
        NOW + 3 * second,
        NOW + 5 * second,
    )


def test_each_model_request_and_each_call_is_announced_as_it_happens() -> None:
    events = MemoryEvents()
    model = ScriptedModel(
        response_body(call("lookup", "a", "c1"), call("note", "b", "c2"), input_tokens=300),
        answer(output_tokens=40),
    )
    run(agent(model, events=events))

    assert events.names() == [
        "llm.started",
        "llm.completed",
        "tool.started",  # the read
        "tool.completed",
        "tool.started",  # then the write
        "tool.completed",
        "llm.started",
        "llm.completed",
    ]
    first, last = events.published[1][1], events.published[-1][1]
    assert (first["ok"], first["error_code"], first["input_tokens"]) == (True, None, 300)
    assert (last["ok"], last["output_tokens"]) == (True, 40)
    assert first["latency_ms"] >= 0
    lookup = events.published[3][1]
    # What ran and how it went: never the arguments or the result.
    assert set(lookup) == {"call_id", "tool", "ok", "error_code", "latency_ms"}
    assert (lookup["call_id"], lookup["tool"], lookup["ok"]) == ("c1", "lookup", True)


def test_a_failed_request_and_a_failed_call_are_announced_with_their_codes() -> None:
    events = MemoryEvents()
    model = ScriptedModel(
        response_body(call("x" * 100, "a", "c1")),  # a made-up name
        {"broken": True},  # the next request fails
    )
    run(agent(model, events=events))

    tool = dict(events.published)["tool.completed"]
    assert (tool["ok"], tool["error_code"], tool["tool"]) == (False, "UNKNOWN_TOOL", "x" * 64)
    failed = events.published[-1]
    assert failed == (
        "llm.completed",
        {
            "ok": False,
            "error_code": "BAD_RESPONSE",
            "input_tokens": 0,
            "output_tokens": 0,
            "latency_ms": 0,
        },
    )


def test_the_forced_final_answer_is_announced_too_but_not_past_the_deadline() -> None:
    events = MemoryEvents()
    run(
        agent(
            ScriptedModel(*tool_turns(2), answer()), limits=Limits(max_iterations=2), events=events
        )
    )
    assert events.names()[-2:] == ["llm.started", "llm.completed"]  # the turn with tools off

    late = MemoryEvents()
    run(agent(ScriptedModel(), deadline=NOW, events=late))
    assert late.names() == []  # no request was made, so none is announced


def test_a_call_kept_before_a_restart_is_not_announced_again() -> None:
    events = MemoryEvents()
    kept = {"c1": ToolResult.success(Value(value="lookup:a"))}
    state = LoopState.start(QUESTION)
    state.pending_calls = [FunctionCall(call_id="c1", name="lookup", arguments='{"key": "a"}')]
    run(agent(ScriptedModel(answer()), ledger=MemoryLedger(kept), events=events), state)
    assert events.names() == ["llm.started", "llm.completed"]  # c1 did not run again
