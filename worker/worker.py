"""The worker: takes runs off the Redis stream and runs them under a Postgres lease.

Delivery is at least once. A job stays pending in the consumer group until its run no longer
needs a worker, and only then is it acknowledged (XACK). A worker that dies leaves its job
pending and its lease unrenewed: another worker reclaims the job (XAUTOCLAIM), claims the
expired lease and resumes the run from its last checkpoint.
"""

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from redis.asyncio import Redis
from redis.exceptions import ResponseError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.ledger import ENDS_AS, RunLedger, RunUnavailable, fail_run
from agent.llm_gateway import Embedder, Model
from agent.loop import AgentLoop
from agent.prompts import CONFIG_VERSION
from app.auth import AuthContext
from app.events import RunEvents, ending
from db.models import RunStatus, StopReason, User
from db.session import tenant_session
from services.carrier import CarrierClient
from services.runs import RUNS_STREAM
from tools.catalog import REGISTRY
from tools.registry import ToolContext
from worker import lease

GROUP = "workers"

logger = structlog.get_logger("worker")


@dataclass(frozen=True)
class Timing:
    lease: timedelta = timedelta(seconds=30)
    heartbeat_seconds: float = 10.0  # a third of the lease: two renewals may fail in a row
    # A job pending this long was left by a worker that died: its lease has run out by now.
    reclaim_idle_ms: int = 60_000
    # How long one read waits for a new job; below the Redis client's 5 s socket timeout.
    block_ms: int = 2_000


@dataclass(frozen=True)
class Job:
    tenant_id: uuid.UUID
    run_id: uuid.UUID


def parse_job(fields: dict[bytes, bytes]) -> Job | None:
    try:
        return Job(uuid.UUID(fields[b"tenant_id"].decode()), uuid.UUID(fields[b"run_id"].decode()))
    except (KeyError, ValueError, UnicodeDecodeError):
        return None


async def principal_of(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, user_id: uuid.UUID
) -> AuthContext | None:
    """Who the run acts for, read again now: a deactivated user's run does not run."""
    async with tenant_session(sessions, tenant_id) as session:
        user = await session.scalar(
            select(User).where(User.tenant_id == tenant_id, User.id == user_id, User.is_active)
        )
    return AuthContext.for_user(user.id, tenant_id, user.role) if user is not None else None


class Worker:
    def __init__(
        self,
        *,
        name: str,
        redis: Redis,
        sessions: async_sessionmaker[AsyncSession],
        model_for: Callable[[str], Model],  # the run's pinned model name -> a model
        embedder: Embedder,
        carrier: CarrierClient,
        timing: Timing = Timing(),
    ) -> None:
        self.name = name
        self.redis = redis
        self.sessions = sessions
        self.model_for = model_for
        self.embedder = embedder
        self.carrier = carrier
        self.timing = timing

    async def setup(self) -> None:
        try:
            # From the start of the stream: jobs queued before the group existed count too.
            await self.redis.xgroup_create(RUNS_STREAM, GROUP, id="0", mkstream=True)
        except ResponseError as error:
            if not str(error).startswith("BUSYGROUP"):
                raise

    async def run_forever(self) -> None:
        await self.setup()
        while True:
            try:
                await self.poll()
            except Exception as error:  # e.g. Postgres or Redis briefly unreachable
                logger.warning("poll_failed", error=type(error).__name__)
                await asyncio.sleep(1)

    async def poll(self) -> int:
        """Handle one job: one a dead worker left behind if there is any, else a new one."""
        _, entries, _ = await self.redis.xautoclaim(
            RUNS_STREAM, GROUP, self.name, self.timing.reclaim_idle_ms, count=1
        )
        if not entries:
            response = await self.redis.xreadgroup(
                GROUP, self.name, {RUNS_STREAM: ">"}, count=1, block=self.timing.block_ms
            )
            entries = [entry for _, stream_entries in response for entry in stream_entries]
        for entry_id, fields in entries:
            await self.handle(entry_id, fields)
        return len(entries)

    async def handle(self, entry_id: bytes, fields: dict[bytes, bytes]) -> None:
        job = parse_job(fields)
        if job is None:
            logger.warning("job_malformed", entry_id=entry_id.decode())
            await self.redis.xack(RUNS_STREAM, GROUP, entry_id)
            return
        log = logger.bind(run_id=str(job.run_id), tenant_id=str(job.tenant_id))
        claimed = await lease.claim(
            self.sessions, job.tenant_id, job.run_id, self.name, self.timing.lease
        )
        if claimed:
            log.info("run_claimed", worker=self.name)
            try:
                await self.supervise(job)
            except Exception as error:
                # A run that breaks the worker would break the next one too (a poison run):
                # end it rather than let it be reclaimed for ever. Only the type is logged,
                # since the message can carry the run's content.
                log.error("run_broke_the_worker", error=type(error).__name__)
                await self.fail(job, "WORKER_ERROR")
        # Acknowledged only once no worker needs to run it: finished, failed or cancelled.
        # A run another worker holds stays pending, so it is reclaimed if that worker dies.
        if not await lease.needs_a_worker(self.sessions, job.tenant_id, job.run_id):
            await self.redis.xack(RUNS_STREAM, GROUP, entry_id)

    async def supervise(self, job: Job) -> None:
        """Run the job while renewing its lease; stop it if the lease is lost."""
        task = asyncio.create_task(self.execute(job))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=self.timing.heartbeat_seconds)
                if task.done():
                    break
                renewed = await lease.renew(
                    self.sessions, job.tenant_id, job.run_id, self.name, self.timing.lease
                )
                if not renewed:
                    logger.warning("lease_lost", run_id=str(job.run_id), worker=self.name)
                    task.cancel()
                    await asyncio.wait({task})
        finally:
            task.cancel()  # does nothing once it is done; stops it if this worker is stopped
        if not task.cancelled():
            task.result()  # raises what the run raised

    async def execute(self, job: Job) -> None:
        events = RunEvents(self.redis, job.run_id)
        await events.publish("run.started")  # what time to first event measures
        try:
            opened = await RunLedger.open(self.sessions, job.tenant_id, job.run_id, owner=self.name)
        except RunUnavailable:
            return  # e.g. cancelled between the claim and now
        if opened.config_version != CONFIG_VERSION:
            # Resuming under different instructions would mix two configurations in one run.
            await self.fail(job, "CONFIG_CHANGED")
            return
        principal = await principal_of(self.sessions, job.tenant_id, opened.principal_user_id)
        if principal is None:
            await self.fail(job, "PRINCIPAL_INACTIVE")
            return
        context = ToolContext(
            auth=principal,  # from the run, never from the model
            sessions=self.sessions,
            run_id=job.run_id,
            call_id="",  # set for each call
            now=datetime.now(UTC),  # set for each call
            embedder=self.embedder,
            carrier=self.carrier,
        )
        loop = AgentLoop(
            self.model_for(opened.model),
            REGISTRY,
            context,
            deadline=opened.deadline,
            ledger=opened.ledger,
            events=events,
        )
        try:
            state = await loop.run(opened.state)
        except RunUnavailable:
            logger.info("run_moved_on", run_id=str(job.run_id))  # cancelled, or taken over
            return
        logger.info("run_finished", run_id=str(job.run_id), stop_reason=state.stop_reason)
        if state.stop_reason is not None:  # always, once run() returns
            status = ENDS_AS.get(state.stop_reason, RunStatus.COMPLETED)
            event, data = ending(job.run_id, status, state.stop_reason, state.error_code)
            await events.publish(event, **data)

    async def fail(self, job: Job, code: str) -> None:
        if await fail_run(self.sessions, job.tenant_id, job.run_id, owner=self.name, code=code):
            event, data = ending(job.run_id, RunStatus.FAILED, StopReason.ERROR, code)
            await RunEvents(self.redis, job.run_id).publish(event, **data)
        logger.warning("run_failed", run_id=str(job.run_id), error_code=code)
