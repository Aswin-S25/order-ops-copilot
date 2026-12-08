"""The /runs endpoints (api.md): a run's status, stop reason and usage, and its events."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app import events
from app.auth import AuthContext, Scope
from app.dependencies import DbSessionsDep, RedisDep, require_scope
from app.errors import NotFoundError
from db.models import RunRoute, RunStatus, StopReason
from db.session import tenant_session
from services import runs
from services.runs import RunView

router = APIRouter(prefix="/runs", tags=["runs"])

Chatter = Annotated[AuthContext, Depends(require_scope(Scope.CONVERSATIONS))]
# The id of the last event the client saw: a Redis stream entry id, "<ms>-<seq>".
LastEventId = Annotated[str | None, Header(alias="Last-Event-ID", pattern=r"^\d{1,20}-\d{1,20}$")]


class UsageResponse(BaseModel):
    iterations: int
    tokens_in: int
    tokens_out: int
    cost_usd_micros: int | None  # None once a model with no known price answered


class RunResponse(BaseModel):
    id: uuid.UUID
    conversation_id: uuid.UUID
    status: RunStatus
    route: RunRoute | None
    stop_reason: StopReason | None
    error_code: str | None
    model: str
    usage: UsageResponse
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    deadline_at: datetime

    @classmethod
    def from_view(cls, view: RunView) -> "RunResponse":
        run = view.run
        return cls(
            id=run.id,
            conversation_id=run.conversation_id,
            status=run.status,
            route=run.route,
            stop_reason=run.stop_reason,
            error_code=run.error_code,
            model=run.model,
            usage=UsageResponse(
                iterations=run.iteration,
                tokens_in=run.tokens_in,
                tokens_out=run.tokens_out,
                cost_usd_micros=run.cost_usd_micros if view.cost_known else None,
            ),
            created_at=run.created_at,
            started_at=run.started_at,
            finished_at=run.finished_at,
            deadline_at=run.deadline_at,
        )


@router.get("/{run_id}")
async def get_run(run_id: uuid.UUID, auth: Chatter, sessions: DbSessionsDep) -> RunResponse:
    async with tenant_session(sessions, auth.tenant_id) as session:
        view = await runs.get_run(session, auth, run_id)
    if view is None:
        # Not yours, another tenant's, or no such run: one answer.
        raise NotFoundError("Run not found.")
    return RunResponse.from_view(view)


@router.get("/{run_id}/events", response_class=StreamingResponse)
async def run_events(
    run_id: uuid.UUID,
    auth: Chatter,
    sessions: DbSessionsDep,
    redis: RedisDep,
    last_event_id: LastEventId = None,
) -> StreamingResponse:
    """Server-Sent Events, read with fetch() so the Bearer header can be sent (OD-4)."""
    async with tenant_session(sessions, auth.tenant_id) as session:
        view = await runs.get_run(session, auth, run_id)
    if view is None:
        raise NotFoundError("Run not found.")
    return StreamingResponse(
        events.follow(redis, sessions, auth, run_id, after=last_event_id),
        media_type="text/event-stream",
        # no-store: events are per user; no buffering, or a proxy would hold them back.
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
