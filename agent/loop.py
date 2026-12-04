"""The agent loop: a model turn, the tools it asks for, their results, until an answer.

The loop only computes. Everything it knows is one JSON-serialisable LoopState, so Step 4.3
can store it at every step boundary and a run can resume from it after a crash.
"""

import asyncio
import dataclasses
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel

from agent.llm_gateway import FunctionCall, LLMError, Model, ModelRequest, ModelTurn
from agent.prompts import INSTRUCTIONS
from db.models import StopReason
from services.keys import canonical_json, sha256_hex
from tools.registry import Registry, SideEffect, ToolContext, ToolResult

FALLBACK_ANSWER = "Sorry, I couldn't finish that. Please try again, or ask a support agent."


@dataclass(frozen=True)
class Limits:
    max_iterations: int = 8
    max_tokens: int = 60_000
    max_cost_usd_micros: int = 50_000
    max_identical_calls: int = 2


class LoopState(BaseModel):
    """Everything the loop knows. Stored as the run's checkpoint (Step 4.3)."""

    input_items: list[dict[str, Any]]
    pending_calls: list[FunctionCall] = []
    iterations: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd_micros: int = 0
    cost_known: bool = True  # False once any turn came from a model with no price
    call_counts: dict[str, int] = {}
    stop_reason: StopReason | None = None
    error_code: str | None = None
    answer: str | None = None

    @classmethod
    def start(cls, question: str) -> "LoopState":
        return cls(input_items=[{"role": "user", "content": question}])


def fingerprint(call: FunctionCall) -> str:
    """The same tool with the same arguments, however the JSON was spaced or ordered."""
    try:
        arguments: Any = json.loads(call.arguments)
    except json.JSONDecodeError:
        arguments = call.arguments
    return sha256_hex(canonical_json([call.name, arguments]))


def not_run(reason: str) -> ToolResult:
    return ToolResult.failure("NOT_RUN", reason, retryable=False)


class AgentLoop:
    def __init__(
        self,
        model: Model,
        registry: Registry,
        context: ToolContext,
        *,
        deadline: datetime,
        limits: Limits = Limits(),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.model = model
        self.registry = registry
        self.context = context
        self.deadline = deadline
        self.limits = limits
        self.clock = clock

    async def run(self, state: LoopState) -> LoopState:
        while state.stop_reason is None:
            await self.answer_pending(state)
            limit = self.limit_reached(state)
            if limit is not None:
                await self.finish(state, limit)
            else:
                await self.take_turn(state)
        return state

    def limit_reached(self, state: LoopState) -> StopReason | None:
        if self.clock() >= self.deadline:
            return StopReason.DEADLINE
        if state.iterations >= self.limits.max_iterations:
            return StopReason.MAX_ITERATIONS
        if state.tokens_in + state.tokens_out >= self.limits.max_tokens:
            return StopReason.TOKEN_BUDGET
        # Turns with no price add nothing, so the known cost is a lower bound: if even that
        # has reached the limit, the real cost has too.
        if state.cost_usd_micros >= self.limits.max_cost_usd_micros:
            return StopReason.COST_BUDGET
        return None

    async def take_turn(self, state: LoopState) -> None:
        try:
            turn = await self.model.respond(self.request(state, "auto"))
        except LLMError as error:
            self.fail(state, error.code)
            return
        state.iterations += 1
        self.record(state, turn)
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
            # item list stays valid, and ask for a final answer.
            for call in turn.function_calls:
                self.answer(state, call, not_run("The same call kept repeating."))
            await self.finish(state, StopReason.DUPLICATE_CALLS)
            return
        state.pending_calls = list(turn.function_calls)

    async def answer_pending(self, state: LoopState) -> None:
        """Run the pending calls: reads side by side, then writes one at a time, in order.

        Every function_call gets exactly one function_call_output, in the order asked.
        After a crash the same calls run again; writes are idempotent per call_id (ADR-0008).
        """
        calls = state.pending_calls
        if not calls:
            return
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
        context = dataclasses.replace(self.context, call_id=call.call_id, now=self.clock())
        return await self.registry.call(context, call.name, call.arguments)

    def answer(self, state: LoopState, call: FunctionCall, result: ToolResult) -> None:
        state.input_items.append(
            {"type": "function_call_output", "call_id": call.call_id, "output": result.output()}
        )

    async def finish(self, state: LoopState, reason: StopReason) -> None:
        """Stop for `reason`, and still answer the user if there is time for one more turn."""
        state.stop_reason = reason
        state.answer = FALLBACK_ANSWER
        if reason is StopReason.DEADLINE:
            return
        try:
            turn = await self.model.respond(self.request(state, "none"))
        except LLMError as error:
            state.error_code = error.code
            return
        self.record(state, turn)
        for call in turn.function_calls:  # tools were off; if it asked anyway, it ends here
            self.answer(state, call, not_run("The run has ended."))
        if turn.text:
            state.answer = turn.text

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
