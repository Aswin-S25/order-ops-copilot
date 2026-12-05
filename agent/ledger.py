"""A run's ledger in Postgres: every model request and tool call as a step, and the loop's
state as the run's checkpoint, so a run restored after a crash continues where it stopped.

Each write is one tenant-scoped transaction. A checkpoint only applies on top of the one this
ledger last wrote (checkpoint_seq), and only while this ledger's worker still holds the run's
lease, so a ledger that fell behind, because another worker took the run over, is refused
instead of overwriting newer state.
"""

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.loop import FALLBACK_ANSWER, LoopState, ModelStep, ToolStep
from db.models import (
    AgentRun,
    AgentStep,
    Message,
    MessageRole,
    RunStatus,
    StepKind,
    StepStatus,
    StopReason,
)
from db.session import tenant_session
from services.keys import idempotency_key
from tools.registry import SideEffect, ToolResult

# The run's status once it stops; every other stop reason (an answer, a limit) is COMPLETED.
ENDS_AS = {StopReason.ERROR: RunStatus.FAILED, StopReason.CANCELLED: RunStatus.CANCELLED}


class RunUnavailable(Exception):
    """The run is missing, not running, or moved on without this ledger: stop working on it."""


@dataclass(frozen=True)
class OpenRun:
    ledger: "RunLedger"
    state: LoopState  # the last checkpoint
    deadline: datetime
    principal_user_id: uuid.UUID  # who the run acts for
    model: str  # pinned when the run was created
    config_version: str


def latency_ms(started: datetime, finished: datetime) -> int:
    return round((finished - started).total_seconds() * 1000)


def stored_args(arguments: str) -> dict[str, Any]:
    """The arguments as a JSON object, to query; anything else is kept as the text it was."""
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError:
        parsed = None
    return parsed if isinstance(parsed, dict) else {"unparsed": arguments}


class RunLedger:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        run: AgentRun,
        *,
        next_seq: int,
        results: dict[str, ToolResult],
        owner: str | None,
    ) -> None:
        self.sessions = sessions
        self.tenant_id = run.tenant_id
        self.run_id = run.id
        self.conversation_id = run.conversation_id
        self.checkpoint_seq = run.checkpoint_seq
        self.next_seq = next_seq
        self.results = results  # by call_id: the calls that ran before this ledger was opened
        self.owner = owner  # the worker holding the lease; None for a run with no lease

    @classmethod
    async def open(
        cls,
        sessions: async_sessionmaker[AsyncSession],
        tenant_id: uuid.UUID,
        run_id: uuid.UUID,
        *,
        owner: str | None = None,
    ) -> OpenRun:
        """Load a running run: its last checkpoint and the calls it already made."""
        async with tenant_session(sessions, tenant_id) as session:
            run = await session.scalar(
                select(AgentRun).where(AgentRun.tenant_id == tenant_id, AgentRun.id == run_id)
            )
            if run is None or run.status != RunStatus.RUNNING or run.checkpoint is None:
                raise RunUnavailable("there is no running run with this id")
            steps = (
                await session.execute(
                    select(AgentStep.seq, AgentStep.call_id, AgentStep.result).where(
                        AgentStep.tenant_id == tenant_id, AgentStep.run_id == run_id
                    )
                )
            ).all()
        results = {
            call_id: ToolResult.model_validate(result)
            for _, call_id, result in steps
            if call_id is not None and result is not None
        }
        next_seq = max((seq for seq, _, _ in steps), default=0) + 1
        ledger = cls(sessions, run, next_seq=next_seq, results=results, owner=owner)
        return OpenRun(
            ledger,
            LoopState.model_validate(run.checkpoint),
            run.deadline_at,
            run.principal_user_id,
            run.model,
            run.config_version,
        )

    def take_seq(self) -> int:
        seq, self.next_seq = self.next_seq, self.next_seq + 1
        return seq

    def recorded(self, call_id: str) -> ToolResult | None:
        return self.results.get(call_id)

    async def tool_called(self, step: ToolStep) -> None:
        call, result = step.call, step.result
        row = AgentStep(
            tenant_id=self.tenant_id,
            run_id=self.run_id,
            seq=self.take_seq(),
            kind=StepKind.TOOL_CALL,
            status=StepStatus.SUCCEEDED if result.ok else StepStatus.FAILED,
            call_id=call.call_id,
            tool_name=call.name[:64],  # a made-up name may be longer than any real one
            args=stored_args(call.arguments),
            result=json.loads(result.output()),  # what the model read
            idempotency_key=(
                idempotency_key(self.run_id, call.call_id)
                if step.side_effect is SideEffect.WRITE
                else None
            ),
            error_code=result.error["code"] if result.error else None,
            latency_ms=latency_ms(step.started_at, step.finished_at),
            started_at=step.started_at,
            finished_at=step.finished_at,
        )
        async with tenant_session(self.sessions, self.tenant_id) as session:
            session.add(row)

    async def checkpoint(self, state: LoopState, step: ModelStep | None) -> None:
        values: dict[str, Any] = {
            "checkpoint": state.model_dump(mode="json"),
            "checkpoint_seq": AgentRun.checkpoint_seq + 1,
            "iteration": state.iterations,
            "tokens_in": state.tokens_in,
            "tokens_out": state.tokens_out,
            "cost_usd_micros": state.cost_usd_micros,  # the known part (see cost_known)
            "updated_at": func.now(),
        }
        if state.stop_reason is not None:
            values |= {
                "status": ENDS_AS.get(state.stop_reason, RunStatus.COMPLETED),
                "stop_reason": state.stop_reason,
                "error_code": state.error_code,
                "finished_at": func.now(),
                "lease_owner": None,  # nobody needs to run it any more
                "lease_expires_at": None,
            }
        async with tenant_session(self.sessions, self.tenant_id) as session:
            if step is not None:
                session.add(self.model_step(step))
            seq = await session.scalar(
                update(AgentRun)
                .where(
                    AgentRun.tenant_id == self.tenant_id,
                    AgentRun.id == self.run_id,
                    AgentRun.checkpoint_seq == self.checkpoint_seq,
                    AgentRun.status == RunStatus.RUNNING,
                    AgentRun.lease_owner.is_not_distinct_from(self.owner),
                )
                .values(values)
                .returning(AgentRun.checkpoint_seq)
            )
            if seq is None:  # rolls the step back too
                raise RunUnavailable("the run moved on without this ledger")
            if state.stop_reason is not None:
                session.add(
                    Message(
                        tenant_id=self.tenant_id,
                        conversation_id=self.conversation_id,
                        role=MessageRole.ASSISTANT,
                        content=state.answer or FALLBACK_ANSWER,
                        run_id=self.run_id,
                    )
                )
        self.checkpoint_seq = seq

    def model_step(self, step: ModelStep) -> AgentStep:
        turn = step.turn
        return AgentStep(
            tenant_id=self.tenant_id,
            run_id=self.run_id,
            seq=self.take_seq(),
            kind=StepKind.LLM_CALL,
            status=StepStatus.SUCCEEDED if turn is not None else StepStatus.FAILED,
            output_items=turn.output_items if turn is not None else None,  # verbatim
            usage=(
                turn.usage.model_dump()
                | {"cost_usd_micros": turn.cost_usd_micros, "model": turn.model}
                if turn is not None
                else None
            ),
            error_code=step.error_code,
            latency_ms=latency_ms(step.started_at, step.finished_at),
            started_at=step.started_at,
            finished_at=step.finished_at,
        )


async def fail_run(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    *,
    owner: str | None,
    code: str,
) -> bool:
    """End a run the loop cannot carry on with, e.g. one that broke the worker.

    Only while `owner` still holds the run. The user gets the fallback answer.
    """
    async with tenant_session(sessions, tenant_id) as session:
        conversation_id = await session.scalar(
            update(AgentRun)
            .where(
                AgentRun.tenant_id == tenant_id,
                AgentRun.id == run_id,
                AgentRun.status == RunStatus.RUNNING,
                AgentRun.lease_owner.is_not_distinct_from(owner),
            )
            .values(
                status=RunStatus.FAILED,
                stop_reason=StopReason.ERROR,
                error_code=code,
                finished_at=func.now(),
                updated_at=func.now(),
                lease_owner=None,
                lease_expires_at=None,
            )
            .returning(AgentRun.conversation_id)
        )
        if conversation_id is None:
            return False
        session.add(
            Message(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                role=MessageRole.ASSISTANT,
                content=FALLBACK_ANSWER,
                run_id=run_id,
            )
        )
    return True
