"""The agent loop with a scripted model and small fake tools: no database, no network."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from agent.llm_gateway import FunctionCall
from agent.loop import FALLBACK_ANSWER, AgentLoop, Limits, LoopState, fingerprint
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
from tools.registry import Registry, SideEffect, ToolContext, ToolSpec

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


def agent(
    model: ScriptedModel,
    tools: Tools | None = None,
    *,
    limits: Limits = DEFAULT_LIMITS,
    deadline: datetime = NOW + timedelta(minutes=5),
    clock: Any = lambda: NOW,
) -> AgentLoop:
    unused: Any = None  # the fake tools need no database, model or carrier
    context = ToolContext(BUYER, unused, uuid.uuid4(), "", NOW, unused, unused)
    return AgentLoop(
        model,
        (tools or Tools()).registry(),
        context,
        deadline=deadline,
        limits=limits,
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
    tools = Tools()
    later = NOW + timedelta(seconds=30)
    times = iter([NOW, later, later, later])
    model = ScriptedModel(response_body(call("lookup", "x", "c1")), answer())
    run(agent(model, tools, clock=lambda: next(times)))
    assert tools.times == [later]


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
    times = iter([NOW, NOW, NOW + timedelta(minutes=10)])
    state = run(agent(model, deadline=NOW + timedelta(minutes=5), clock=lambda: next(times)))

    assert (state.stop_reason, state.answer) == (StopReason.DEADLINE, FALLBACK_ANSWER)
    assert len(model.requests) == 1
    assert "c1" in outputs(state)  # the pending call was still answered first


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
    model = ScriptedModel(*tool_turns(1), {"broken": True})
    state = run(agent(model, limits=Limits(max_iterations=1)))
    assert (state.stop_reason, state.error_code, state.answer) == (
        StopReason.MAX_ITERATIONS,
        "BAD_RESPONSE",
        FALLBACK_ANSWER,
    )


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
