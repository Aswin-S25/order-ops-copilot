"""The run lease: Redis delivers a job, Postgres decides which worker may run it (ADR-0010).

A worker holds a run while its lease is in the future, and renews it while it works. A
worker that dies stops renewing, so its lease runs out and another worker may claim the run.
"""

import uuid
from datetime import timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db.models import AgentRun, RunStatus
from db.session import tenant_session

# The run still needs a worker: waiting for one, or (perhaps) being run by one.
UNFINISHED = (RunStatus.QUEUED, RunStatus.RUNNING)


async def claim(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    owner: str,
    lease: timedelta,
) -> bool:
    """Take the run if it is waiting, or if the worker running it stopped renewing its lease."""
    async with tenant_session(sessions, tenant_id) as session:
        claimed = await session.scalar(
            update(AgentRun)
            .where(
                AgentRun.tenant_id == tenant_id,
                AgentRun.id == run_id,
                or_(
                    AgentRun.status == RunStatus.QUEUED,
                    and_(
                        AgentRun.status == RunStatus.RUNNING,
                        AgentRun.lease_expires_at < func.now(),
                    ),
                ),
            )
            .values(
                status=RunStatus.RUNNING,
                lease_owner=owner,
                lease_expires_at=func.now() + lease,
                started_at=func.coalesce(AgentRun.started_at, func.now()),
                updated_at=func.now(),
            )
            .returning(AgentRun.id)
        )
    return claimed is not None


async def renew(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    owner: str,
    lease: timedelta,
) -> bool:
    """Extend the lease; False if the run is no longer this worker's to run."""
    async with tenant_session(sessions, tenant_id) as session:
        renewed = await session.scalar(
            update(AgentRun)
            .where(
                AgentRun.tenant_id == tenant_id,
                AgentRun.id == run_id,
                AgentRun.status == RunStatus.RUNNING,
                AgentRun.lease_owner == owner,
            )
            .values(lease_expires_at=func.now() + lease)
            .returning(AgentRun.id)
        )
    return renewed is not None


async def needs_a_worker(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, run_id: uuid.UUID
) -> bool:
    async with tenant_session(sessions, tenant_id) as session:
        status = await session.scalar(
            select(AgentRun.status).where(AgentRun.tenant_id == tenant_id, AgentRun.id == run_id)
        )
    return status in UNFINISHED
