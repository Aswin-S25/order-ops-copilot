"""The worker's background jobs across every tenant: the reconciler and the email dispatcher.

Each finds its work through a SECURITY DEFINER function that returns only (id, tenant_id)
(OD-2, migration 0006), then does the work in a tenant-scoped transaction, where row-level
security applies as everywhere else. Every worker runs both: the work is claimed with a
conditional UPDATE or SKIP LOCKED, so two workers never do the same item twice.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import structlog
from redis.asyncio import Redis
from sqlalchemy import and_, func, or_, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db.models import AgentRun, RunStatus
from db.session import tenant_session
from services.email import Mailer, deliver_next
from services.runs import enqueue_run

# A run untouched this long may have lost its job: its XADD failed, Redis lost the stream,
# or its worker died and nobody reclaimed the job. Well inside the 2-minute run deadline.
REQUEUE_AFTER = timedelta(seconds=30)
BATCH = 100

logger = structlog.get_logger("worker.jobs")

Sessions = async_sessionmaker[AsyncSession]


async def touch_if_stale(
    sessions: Sessions, tenant_id: uuid.UUID, run_id: uuid.UUID, stale_after: timedelta
) -> bool:
    """Mark the run as queued again now, if it is still stale: one worker wins each round."""
    async with tenant_session(sessions, tenant_id) as session:
        touched = await session.scalar(
            update(AgentRun)
            .where(
                AgentRun.tenant_id == tenant_id,
                AgentRun.id == run_id,
                AgentRun.updated_at < func.now() - stale_after,
                or_(
                    AgentRun.status == RunStatus.QUEUED,
                    and_(
                        AgentRun.status == RunStatus.RUNNING,
                        AgentRun.lease_expires_at < func.now() - stale_after,
                    ),
                ),
            )
            .values(updated_at=func.now())
            .returning(AgentRun.id)
        )
    return touched is not None


async def reconcile(
    sessions: Sessions, redis: Redis, *, stale_after: timedelta = REQUEUE_AFTER
) -> int:
    """Queue again every run that may have lost its job. A duplicate job is harmless:
    the lease decides who runs the run, and the extra job is acknowledged once it ends."""
    async with sessions() as session, session.begin():  # no tenant: the function is the way in
        found = (
            await session.execute(
                text("SELECT id, tenant_id FROM runs_to_requeue(:stale_after, :max_rows)"),
                {"stale_after": stale_after, "max_rows": BATCH},
            )
        ).all()
    requeued = 0
    for run_id, tenant_id in found:
        if await touch_if_stale(sessions, tenant_id, run_id, stale_after):
            await enqueue_run(redis, tenant_id, run_id)
            logger.info("run_requeued", run_id=str(run_id), tenant_id=str(tenant_id))
            requeued += 1
    return requeued


async def dispatch_emails(
    sessions: Sessions,
    mailer: Mailer,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    """Try every email that is due, in its tenant's transaction. Returns how many were tried."""
    async with sessions() as session, session.begin():
        due = (
            await session.execute(
                text("SELECT id, tenant_id FROM emails_due(:max_rows)"), {"max_rows": BATCH}
            )
        ).all()
    tried = 0
    for _, tenant_id in due:
        # The tenant's next due email: with SKIP LOCKED, another worker's email is skipped.
        if await deliver_next(sessions, tenant_id, mailer, now=clock()) is not None:
            tried += 1
    return tried


async def every(seconds: float, name: str, job: Callable[[], Awaitable[object]]) -> None:
    """Run `job` every `seconds` for as long as the worker runs; a failure waits a round."""
    while True:
        try:
            await job()
        except Exception as error:  # e.g. Postgres or Redis briefly unreachable
            logger.warning("job_failed", job=name, error=type(error).__name__)
        await asyncio.sleep(seconds)
