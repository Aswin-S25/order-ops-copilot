"""The agent loop: a model turn, the tools it asks for, their results, until an answer.

The loop only computes. Everything it knows is one JSON-serialisable LoopState, handed to a
Ledger at every step boundary, so a run can resume from it after a crash (agent/ledger.py).
Its progress is announced to an Events sink as it happens (app/events.py).
"""

import asyncio
import dataclasses
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from agent.llm_gateway import FunctionCall, LLMError, Model, ModelRequest, ModelTurn
from agent.prompts import INSTRUCTIONS
from db.models import StopReason
from services.keys import canonical_json, sha256_hex
from tools.registry import Registry, SideEffect, ToolContext, ToolResult

FALLBACK_ANSWER = "Sorry, I couldn't finish that. Please try again, or ask a support agent."


@dataclass(frozen=True)
class Limits:
    max_iterations: int = 8  # model turns that may call tools
    max_tokens: int = 60_000  # input plus output over the run; the input grows every turn
    max_cost_usd_micros: int = 50_000  # USD 0.05, against the known part of the cost
    max_identical_calls: int = 2  # the same tool with the same arguments


class LoopState(BaseModel):
    """Everything the loop knows. Stored as the run's checkpoint."""

    input_items: list[dict[str, Any]]  # replayed in full on every turn (store=false)
    pending_calls: list[FunctionCall] = []  # asked for, not answered yet
    iterations: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd_micros: int = 0
    cost_known: bool = True  # False once any turn came from a model with no price
    call_counts: dict[str, int] = {}  # by fingerprint
    stop_reason: StopReason | None = None
    error_code: str | None = None
    answer: str | None = None

    @classmethod
    def start(cls, question: str) -> "LoopState":
        return cls(input_items=[{"role": "user", "content": question}])


@dataclass(frozen=True)
class ModelStep:
    """One request to the model: the turn it returned, or the error code instead."""

    turn: ModelTurn | None
    error_code: str | None
    started_at: datetime
    finished_at: datetime


@dataclass(frozen=True)
class ToolStep:
    """One call that ran, and its result."""

    call: FunctionCall
    side_effect: SideEffect
    result: ToolResult
    started_at: datetime
    finished_at: datetime


class Ledger(Protocol):
    """Where a run's steps and state are kept (agent/ledger.py keeps them in Postgres)."""

    def recorded(self, call_id: str) -> ToolResult | None:
        """The result of a call that already ran in this run, e.g. before a crash."""

    async def tool_called(self, step: ToolStep) -> None:
        """Keep a call that ran, before its result is used."""

    async def checkpoint(self, state: LoopState, step: ModelStep | None) -> None:
        """Keep the state, and the model request that led to it, together. A state with a
        stop reason ends the run."""


class Events(Protocol):
    """Where a run's progress is announced as it happens: hints for a live view, not a record."""

    async def publish(self, event: str, **data: Any) -> None: ...


class NoEvents:
    async def publish(self, event: str, **data: Any) -> None:
        pass


class NoLedger:
    """Keeps nothing: the loop alone, as in tests and evals."""

    def recorded(self, call_id: str) -> ToolResult | None:
        return None

    async def tool_called(self, step: ToolStep) -> None:
        pass

    async def checkpoint(self, state: LoopState, step: ModelStep | None) -> None:
        pass


def fingerprint(call: FunctionCall) -> str:
    """The same tool with the same arguments, however the JSON was spaced or ordered."""
    try:
        arguments: Any = json.loads(call.arguments)
    except json.JSONDecodeError:
        arguments = call.arguments
    return sha256_hex(canonical_json([call.name, arguments]))


def latency_ms(started: datetime, finished: datetime) -> int:
    return round((finished - started).total_seconds() * 1000)


def not_run(reason: str) -> ToolResult:
    return ToolResult.failure("NOT_RUN", reason, retryable=False)


class AgentLoop:
    def __init__(
        self,
        model: Model,
        registry: Registry,
        context: ToolContext,  # the principal's; call_id and now are set for each call
        *,
        deadline: datetime,
        limits: Limits = Limits(),
        ledger: Ledger | None = None,
        events: Events | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.model = model
        self.registry = registry
        self.context = context
        self.deadline = deadline
        self.limits = limits
        self.ledger = ledger or NoLedger()
        self.events = events or NoEvents()
        self.clock = clock

    async def run(self, state: LoopState) -> LoopState:
        """Advance the run until it stops, keeping the state after every step.

        Calls still pending (a resumed run) go first. Every decision is made from the state
        alone, so a run restored from any checkpoint carries on exactly as it would have.
        """
        while state.stop_reason is None:
            if state.pending_calls:
                await self.answer_pending(state)
                await self.ledger.checkpoint(state, None)
            limit = self.limit_reached(state)
            if limit is not None:
                step = await self.finish(state, limit)
            else:
                step = await self.take_turn(state)
            await self.ledger.checkpoint(state, step)
        return state

    def limit_reached(self, state: LoopState) -> StopReason | None:
        if self.clock() >= self.deadline:
            return StopReason.DEADLINE
        if any(count > self.limits.max_identical_calls for count in state.call_counts.values()):
            return StopReason.DUPLICATE_CALLS
        if state.iterations >= self.limits.max_iterations:
            return StopReason.MAX_ITERATIONS
        if state.tokens_in + state.tokens_out >= self.limits.max_tokens:
            return StopReason.TOKEN_BUDGET
        # Turns with no price add nothing, so the known cost is a lower bound: if even that
        # has reached the limit, the real cost has too.
        if state.cost_usd_micros >= self.limits.max_cost_usd_micros:
            return StopReason.COST_BUDGET
        return None

    async def take_turn(self, state: LoopState) -> ModelStep:
        await self.events.publish("llm.started")
        started = self.clock()
        try:
            turn = await self.model.respond(self.request(state, "auto"))
        except LLMError as error:
            self.fail(state, error.code)
            return await self.announce(ModelStep(None, error.code, started, self.clock()))
        state.iterations += 1
        self.record(state, turn)
        self.decide(state, turn)
        return await self.announce(ModelStep(turn, None, started, self.clock()))

    async def announce(self, step: ModelStep) -> ModelStep:
        turn = step.turn
        await self.events.publish(
            "llm.completed",
            ok=turn is not None,
            error_code=step.error_code,
            input_tokens=turn.usage.input_tokens if turn is not None else 0,
            output_tokens=turn.usage.output_tokens if turn is not None else 0,
            latency_ms=latency_ms(step.started_at, step.finished_at),
        )
        return step

    def decide(self, state: LoopState, turn: ModelTurn) -> None:
        """What a turn means: an answer, an error, calls to run, or calls going in circles."""
        if not turn.function_calls:
            if turn.text:
                state.stop_reason, state.answer = StopReason.FINAL_ANSWER, turn.text
            else:
                self.fail(state, "NO_ANSWER")  # e.g. it ran out of tokens while thinking
            return
        for call in turn.function_calls:
            key = fingerprint(call)
            state.call_counts[key] = state.call_counts.get(key, 0) + 1
        if any(
            state.call_counts[fingerprint(call)] > self.limits.max_identical_calls
            for call in turn.function_calls
        ):
            # A model going round in circles: answer the calls without running them, so the
            # item list stays valid. The next limit check ends the run.
            for call in turn.function_calls:
                self.answer(state, call, not_run("The same call kept repeating."))
        else:
            state.pending_calls = list(turn.function_calls)

    async def answer_pending(self, state: LoopState) -> None:
        """Run the pending calls: reads side by side, then writes one at a time, in order.

        Every function_call gets exactly one function_call_output, in the order asked.
        A call the ledger already holds is not run again: its recorded result is used.
        """
        calls = state.pending_calls
        reads = [call for call in calls if self.side_effect(call) is SideEffect.READ]
        results = dict(
            zip(
                (call.call_id for call in reads),
                await asyncio.gather(*(self.call(call) for call in reads)),
                strict=True,
            )
        )
        for call in calls:
            if call.call_id not in results:
                results[call.call_id] = await self.call(call)
        for call in calls:
            self.answer(state, call, results[call.call_id])
        state.pending_calls = []

    def side_effect(self, call: FunctionCall) -> SideEffect:
        spec = self.registry.specs.get(call.name)
        # An unknown name is answered at once with UNKNOWN_TOOL: as harmless as a read.
        return spec.side_effect if spec is not None else SideEffect.READ

    async def call(self, call: FunctionCall) -> ToolResult:
        recorded = self.ledger.recorded(call.call_id)
        if recorded is not None:
            return recorded  # it ran before a restart: a call never runs twice
        tool = call.name[:64]  # a made-up name may be longer than any real one
        await self.events.publish("tool.started", call_id=call.call_id, tool=tool)
        started = self.clock()
        context = dataclasses.replace(self.context, call_id=call.call_id, now=started)
        result = await self.registry.call(context, call.name, call.arguments)
        step = ToolStep(call, self.side_effect(call), result, started, self.clock())
        await self.ledger.tool_called(step)
        # What ran and how it went; never the arguments or the result, which can be personal.
        await self.events.publish(
            "tool.completed",
            call_id=call.call_id,
            tool=tool,
            ok=result.ok,
            error_code=result.error["code"] if result.error else None,
            latency_ms=latency_ms(step.started_at, step.finished_at),
        )
        return result

    def answer(self, state: LoopState, call: FunctionCall, result: ToolResult) -> None:
        state.input_items.append(
            {"type": "function_call_output", "call_id": call.call_id, "output": result.output()}
        )

    async def finish(self, state: LoopState, reason: StopReason) -> ModelStep | None:
        """Stop for `reason`, and still answer the user if there is time for one more turn."""
        state.stop_reason = reason
        state.answer = FALLBACK_ANSWER
        if reason is StopReason.DEADLINE:
            return None
        await self.events.publish("llm.started")
        started = self.clock()
        try:
            turn = await self.model.respond(self.request(state, "none"))
        except LLMError as error:
            state.error_code = error.code
            return await self.announce(ModelStep(None, error.code, started, self.clock()))
        self.record(state, turn)
        for call in turn.function_calls:  # tools were off; if it asked anyway, it ends here
            self.answer(state, call, not_run("The run has ended."))
        if turn.text:
            state.answer = turn.text
        return await self.announce(ModelStep(turn, None, started, self.clock()))

    def fail(self, state: LoopState, code: str) -> None:
        state.stop_reason, state.error_code, state.answer = StopReason.ERROR, code, FALLBACK_ANSWER

    def record(self, state: LoopState, turn: ModelTurn) -> None:
        state.input_items.extend(turn.output_items)
        state.tokens_in += turn.usage.input_tokens
        state.tokens_out += turn.usage.output_tokens
        if turn.cost_usd_micros is None:
            state.cost_known = False
        else:
            state.cost_usd_micros += turn.cost_usd_micros

    def request(self, state: LoopState, tool_choice: Literal["auto", "none"]) -> ModelRequest:
        return ModelRequest(
            instructions=INSTRUCTIONS,
            input_items=list(state.input_items),  # a copy: the state keeps growing
            tools=self.registry.openai_tools(self.context.auth),
            tool_choice=tool_choice,
        )
