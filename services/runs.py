"""Agent runs: what a caller may see of one, and the queue that tells a worker to run it.

Postgres holds the run; the Redis stream only says "this run is waiting" (ADR-0010). A job
lost between the commit and XADD leaves a queued run behind, which the reconciler finds and
queues again (Step 4.6), so a failed XADD loses nothing.
"""

import uuid
from dataclasses import dataclass

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.auth import AuthContext
from db.models import AgentRun, UserRole

RUNS_STREAM = "runs"  # the workers' consumer group reads it (Step 4.5)

logger = structlog.get_logger("services.runs")


@dataclass(frozen=True)
class RunView:
    run: AgentRun  # without its checkpoint, which can be large
    cost_known: bool  # False once a model with no price answered: the cost is a lower bound


def visible_runs(auth: AuthContext) -> Select[tuple[AgentRun, bool | None]]:
    query = (
        select(AgentRun, AgentRun.checkpoint["cost_known"].as_boolean())
        .options(defer(AgentRun.checkpoint))
        .where(AgentRun.tenant_id == auth.tenant_id)
    )
    if auth.role is not UserRole.SUPPORT:
        query = query.where(AgentRun.principal_user_id == auth.user_id)
    return query


async def get_run(session: AsyncSession, auth: AuthContext, run_id: uuid.UUID) -> RunView | None:
    row = (await session.execute(visible_runs(auth).where(AgentRun.id == run_id))).one_or_none()
    if row is None:
        return None
    run, cost_known = row
    return RunView(run, cost_known is not False)  # no checkpoint yet: nothing spent


async def enqueue_run(redis: Redis, tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    """Tell the workers a committed run is waiting. If Redis is down the run stays queued."""
    try:
        await redis.xadd(RUNS_STREAM, {"tenant_id": str(tenant_id), "run_id": str(run_id)})
    except RedisError as error:
        logger.warning("enqueue_failed", run_id=str(run_id), error=type(error).__name__)
