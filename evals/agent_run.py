"""A real run through the worker on the dev database: `uv run python -m evals.agent_run`.

Seed buyer asha asks about ORD-1001. The message is posted the way the API posts it, and two
workers run it with the real model and the real tools; the carrier is an in-process stand-in
that knows no parcels, so the stored tracking is used. The first worker "dies" while its
second model request is in flight; the second worker waits for that lease to run out, claims
the run and finishes it from the last checkpoint, so OpenAI is sent the model's own items
back as the database kept them. The run's event stream is printed too: both workers'
events, ending with the stop reason.

The job is handed to the workers directly, not through the Redis stream, so jobs already
queued in the dev stream are left alone. Uses OPENAI_API_KEY, OPENAI_MODEL and
OPENAI_REASONING_EFFORT: a few tenths of a cent.
"""

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.llm_gateway import (
    Model,
    ModelRequest,
    ModelTurn,
    OpenAIEmbedder,
    OpenAIModel,
    create_openai_client,
)
from agent.loop import LoopState
from app.auth import AuthContext
from app.config import Settings, get_settings
from app.events import stream_key
from app.logging_config import configure_logging
from app.redis_client import create_redis
from db.engine import create_engine
from db.models import AgentRun, AgentStep, RunStatus, UserRole
from db.seed import seed_id
from db.session import create_session_factory, tenant_session
from mock_carrier.app import MockCarrier
from services import conversations
from services.carrier import CarrierClient
from worker.worker import Timing, Worker

QUESTION = "Where is my order ORD-1001, and can I still return it?"
# A short lease, so the second worker does not wait long for the first one's to run out.
TIMING = Timing(lease=timedelta(seconds=3), heartbeat_seconds=1.0)

logger = structlog.get_logger("evals.agent_run")

Sessions = async_sessionmaker[AsyncSession]


class StallsOnSecondRequest:
    """The real model for one request, then a request that never returns: a dying worker."""

    def __init__(self, model: Model, stuck: asyncio.Event) -> None:
        self.model = model
        self.requests = 0
        self.stuck = stuck

    async def respond(self, request: ModelRequest) -> ModelTurn:
        self.requests += 1
        if self.requests > 1:
            self.stuck.set()
            await asyncio.Event().wait()
        return await self.model.respond(request)


async def post_question(sessions: Sessions, asha: AuthContext, model: str) -> uuid.UUID:
    """What POST /conversations and POST /conversations/{id}/messages do."""
    async with tenant_session(sessions, asha.tenant_id) as session:
        conversation = await conversations.create_conversation(session, asha)
    async with tenant_session(sessions, asha.tenant_id) as session:
        posted = await conversations.post_message(
            session, asha, conversation.id, QUESTION, key=None, model=model, now=datetime.now(UTC)
        )
    if posted is None:
        raise SystemExit("The seed is missing: run `uv run python -m db.seed` first.")
    return posted.run_id


async def count_steps(sessions: Sessions, tenant_id: uuid.UUID, run_id: uuid.UUID) -> int:
    async with tenant_session(sessions, tenant_id) as session:
        count = await session.scalar(
            select(func.count()).select_from(AgentStep).where(AgentStep.run_id == run_id)
        )
    return count or 0


async def status_of(sessions: Sessions, tenant_id: uuid.UUID, run_id: uuid.UUID) -> RunStatus:
    async with tenant_session(sessions, tenant_id) as session:
        return await session.scalar(
            select(AgentRun.status).where(AgentRun.tenant_id == tenant_id, AgentRun.id == run_id)
        )


async def main(settings: Settings) -> None:
    configure_logging(level=settings.log_level, json_logs=settings.env != "dev")
    if settings.env == "prod":
        raise SystemExit("Refusing to run as a seeded demo user: ENV=prod")
    engine = create_engine(settings, application_name="order-ops-agent-run")
    sessions = create_session_factory(engine)
    redis = create_redis(settings)
    client = create_openai_client(settings)
    carrier = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=MockCarrier().app()), base_url="http://carrier"
    )
    asha = AuthContext.for_user(
        seed_id("alpha-market", "user", "asha"), seed_id("alpha-market"), UserRole.BUYER
    )
    stuck = asyncio.Event()  # set once the first worker's second request hangs

    def real(model: str) -> Model:
        return OpenAIModel(client, model, settings.openai_reasoning_effort)

    def dying(model: str) -> Model:
        return StallsOnSecondRequest(real(model), stuck)

    def worker(name: str, model_for: Callable[[str], Model]) -> Worker:
        return Worker(
            name=name,
            redis=redis,
            sessions=sessions,
            model_for=model_for,
            embedder=OpenAIEmbedder(client, settings.openai_embedding_model),
            carrier=CarrierClient(carrier),
            timing=TIMING,
        )

    try:
        run_id = await post_question(sessions, asha, settings.openai_model)
        job = {b"tenant_id": str(asha.tenant_id).encode(), b"run_id": str(run_id).encode()}

        first = asyncio.create_task(worker("eval-dying", dying).handle(b"0-0", job))
        stalled = asyncio.create_task(stuck.wait())
        await asyncio.wait({first, stalled}, return_when=asyncio.FIRST_COMPLETED)
        killed = not first.done()  # False if the model answered in one request
        first.cancel()  # the process dies: no clean-up, its lease left to run out
        stalled.cancel()
        await asyncio.gather(first, stalled, return_exceptions=True)
        steps_before_the_kill = await count_steps(sessions, asha.tenant_id, run_id)

        rescuer = worker("eval-rescuer", real)
        while await status_of(sessions, asha.tenant_id, run_id) is RunStatus.RUNNING:
            await rescuer.handle(b"0-0", job)  # claims nothing until the lease has run out
            await asyncio.sleep(0.5)

        async with tenant_session(sessions, asha.tenant_id) as session:
            run = await session.get_one(AgentRun, run_id)
            steps = (
                await session.scalars(
                    select(AgentStep).where(AgentStep.run_id == run_id).order_by(AgentStep.seq)
                )
            ).all()
        events = await redis.xrange(stream_key(run_id))
    finally:
        await carrier.aclose()
        await client.close()
        await redis.aclose()
        await engine.dispose()
    state = LoopState.model_validate(run.checkpoint)
    logger.info(
        "agent_run",
        run_id=str(run_id),
        status=run.status,
        stop_reason=run.stop_reason,
        error_code=run.error_code,
        iterations=run.iteration,
        tokens_in=run.tokens_in,
        tokens_out=run.tokens_out,
        cost_usd_micros=run.cost_usd_micros if state.cost_known else None,
        checkpoints=run.checkpoint_seq,
        killed=killed,
        steps_before_the_kill=steps_before_the_kill,
    )
    logger.info(
        "agent_steps",
        steps=[f"{step.seq} {step.tool_name or step.kind} {step.status}" for step in steps],
    )
    logger.info("agent_events", events=[fields[b"event"].decode() for _, fields in events])
    logger.info("agent_answer", answer=state.answer)


if __name__ == "__main__":
    asyncio.run(main(get_settings()))
