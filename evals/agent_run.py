"""A real run of the agent loop on the dev database: `uv run python -m evals.agent_run`.

Seed buyer asha asks about ORD-1001. The real model chooses the tools and the real tools
answer from the dev database; the carrier is an in-process stand-in that knows no parcels,
so the stored tracking is used. The run is stored like any other, and its worker "dies" right
after the first checkpoint: a second ledger reopens the run from Postgres and finishes it, so
OpenAI is sent the model's own items back as the database kept them.
Uses OPENAI_API_KEY, OPENAI_MODEL and OPENAI_REASONING_EFFORT: a few tenths of a cent.
"""

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.ledger import RunLedger
from agent.llm_gateway import OpenAIEmbedder, OpenAIModel, create_openai_client
from agent.loop import AgentLoop, LoopState, ModelStep
from agent.prompts import CONFIG_VERSION
from app.auth import AuthContext
from app.config import Settings, get_settings
from app.logging_config import configure_logging
from db.engine import create_engine
from db.models import (
    AgentRun,
    AgentStep,
    Conversation,
    Message,
    MessageRole,
    RunRoute,
    RunStatus,
    UserRole,
)
from db.seed import seed_id
from db.session import create_session_factory, tenant_session
from mock_carrier.app import MockCarrier
from services.carrier import CarrierClient
from tools.catalog import REGISTRY
from tools.registry import ToolContext

QUESTION = "Where is my order ORD-1001, and can I still return it?"

logger = structlog.get_logger("evals.agent_run")


class WorkerKilled(Exception):
    pass


class KilledAfterFirstCheckpoint(RunLedger):
    """Stops the run right after its first checkpoint is stored, as a dying worker would."""

    async def checkpoint(self, state: LoopState, step: ModelStep | None) -> None:
        await super().checkpoint(state, step)
        raise WorkerKilled


async def create_run(
    sessions: async_sessionmaker[AsyncSession], auth: AuthContext, model: str, now: datetime
) -> uuid.UUID:
    """What posting a message will do (Step 4.4), in short: the question and a running run."""
    conversation = Conversation(id=uuid.uuid4(), tenant_id=auth.tenant_id, user_id=auth.user_id)
    run = AgentRun(
        id=uuid.uuid4(),
        tenant_id=auth.tenant_id,
        conversation_id=conversation.id,
        principal_user_id=auth.user_id,
        route=RunRoute.AGENT,
        status=RunStatus.RUNNING,
        config_version=CONFIG_VERSION,
        model=model,
        deadline_at=now + timedelta(minutes=2),
        checkpoint=LoopState.start(QUESTION).model_dump(mode="json"),
        started_at=now,
    )
    question = Message(
        tenant_id=auth.tenant_id,
        conversation_id=conversation.id,
        role=MessageRole.USER,
        content=QUESTION,
    )
    async with tenant_session(sessions, auth.tenant_id) as session:
        session.add(conversation)
        # No relationship() links these models, so the ORM does not know the conversation
        # must be inserted first. Flushing it on its own sets the order.
        await session.flush()
        session.add_all([run, question])
    return run.id


async def main(settings: Settings) -> None:
    configure_logging(level=settings.log_level, json_logs=settings.env != "dev")
    if settings.env == "prod":
        raise SystemExit("Refusing to run as a seeded demo user: ENV=prod")
    now = datetime.now(UTC)
    engine = create_engine(settings, application_name="order-ops-agent-run")
    sessions = create_session_factory(engine)
    client = create_openai_client(settings)
    carrier = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=MockCarrier().app()), base_url="http://carrier"
    )
    asha = AuthContext.for_user(
        seed_id("alpha-market", "user", "asha"), seed_id("alpha-market"), UserRole.BUYER
    )
    model = OpenAIModel(client, settings.openai_model, settings.openai_reasoning_effort)
    try:
        run_id = await create_run(sessions, asha, settings.openai_model, now)
        context = ToolContext(
            auth=asha,
            sessions=sessions,
            run_id=run_id,
            call_id="",
            now=now,
            embedder=OpenAIEmbedder(client, settings.openai_embedding_model),
            carrier=CarrierClient(carrier),
        )
        first = await KilledAfterFirstCheckpoint.open(sessions, asha.tenant_id, run_id)
        with contextlib.suppress(WorkerKilled):
            loop = AgentLoop(model, REGISTRY, context, deadline=first.deadline, ledger=first.ledger)
            await loop.run(first.state)
        resumed = await RunLedger.open(sessions, asha.tenant_id, run_id)
        resumed_with = [call.name for call in resumed.state.pending_calls]
        loop = AgentLoop(model, REGISTRY, context, deadline=resumed.deadline, ledger=resumed.ledger)
        state = await loop.run(resumed.state)
        async with tenant_session(sessions, asha.tenant_id) as session:
            run = await session.get_one(AgentRun, run_id)
            steps = (
                await session.scalars(
                    select(AgentStep).where(AgentStep.run_id == run_id).order_by(AgentStep.seq)
                )
            ).all()
    finally:
        await carrier.aclose()
        await client.close()
        await engine.dispose()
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
        resumed_with=resumed_with,
    )
    logger.info(
        "agent_steps",
        steps=[f"{step.seq} {step.tool_name or step.kind} {step.status}" for step in steps],
    )
    logger.info("agent_answer", answer=state.answer)


if __name__ == "__main__":
    asyncio.run(main(get_settings()))
