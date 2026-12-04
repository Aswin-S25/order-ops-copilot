"""A real run of the agent loop on the dev database: `uv run python -m evals.agent_run`.

Seed buyer asha asks about ORD-1001. The real model chooses the tools and the real tools
answer from the dev database; the carrier is an in-process stand-in that knows no parcels,
so the stored tracking is used. Nothing about the run is stored yet (Step 4.3).
Uses OPENAI_API_KEY, OPENAI_MODEL and OPENAI_REASONING_EFFORT: about a tenth of a cent.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import structlog

from agent.llm_gateway import OpenAIEmbedder, OpenAIModel, create_openai_client
from agent.loop import AgentLoop, LoopState
from app.auth import AuthContext
from app.config import Settings, get_settings
from app.logging_config import configure_logging
from db.engine import create_engine
from db.models import UserRole
from db.seed import seed_id
from db.session import create_session_factory
from mock_carrier.app import MockCarrier
from services.carrier import CarrierClient
from tools.catalog import REGISTRY
from tools.registry import ToolContext

QUESTION = "Where is my order ORD-1001, and can I still return it?"

logger = structlog.get_logger("evals.agent_run")


async def main(settings: Settings) -> None:
    configure_logging(level=settings.log_level, json_logs=settings.env != "dev")
    if settings.env == "prod":
        raise SystemExit("Refusing to run as a seeded demo user: ENV=prod")
    now = datetime.now(UTC)
    engine = create_engine(settings, application_name="order-ops-agent-run")
    client = create_openai_client(settings)
    carrier = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=MockCarrier().app()), base_url="http://carrier"
    )
    asha = AuthContext.for_user(
        seed_id("alpha-market", "user", "asha"), seed_id("alpha-market"), UserRole.BUYER
    )
    context = ToolContext(
        auth=asha,
        sessions=create_session_factory(engine),
        run_id=uuid.uuid4(),
        call_id="",
        now=now,
        embedder=OpenAIEmbedder(client, settings.openai_embedding_model),
        carrier=CarrierClient(carrier),
    )
    model = OpenAIModel(client, settings.openai_model, settings.openai_reasoning_effort)
    loop = AgentLoop(model, REGISTRY, context, deadline=now + timedelta(minutes=2))
    try:
        state = await loop.run(LoopState.start(QUESTION))
    finally:
        await carrier.aclose()
        await client.close()
        await engine.dispose()
    logger.info(
        "agent_run",
        stop_reason=state.stop_reason,
        error_code=state.error_code,
        iterations=state.iterations,
        tools=[item["name"] for item in state.input_items if item.get("type") == "function_call"],
        tokens_in=state.tokens_in,
        tokens_out=state.tokens_out,
        cost_usd_micros=state.cost_usd_micros if state.cost_known else None,
    )
    logger.info("agent_answer", answer=state.answer)


if __name__ == "__main__":
    asyncio.run(main(get_settings()))
