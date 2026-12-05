"""The /runs endpoints (api.md): a run's status, stop reason and usage."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.auth import AuthContext, Scope
from app.dependencies import DbSessionsDep, require_scope
from app.errors import NotFoundError
from db.models import RunRoute, RunStatus, StopReason
from db.session import tenant_session
from services import runs
from services.runs import RunView

router = APIRouter(prefix="/runs", tags=["runs"])

Chatter = Annotated[AuthContext, Depends(require_scope(Scope.CONVERSATIONS))]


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
