"""Load the policy corpus into the dev database: `uv run python -m db.load_policies`.

Every seeded tenant gets the files in db/policies, embedded with the real model (your
OPENAI_API_KEY from .env, a few cents at most). Running it again embeds only files
that changed since the last run.
"""

import asyncio
from pathlib import Path

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.llm_gateway import Embedder, OpenAIEmbedder, create_openai_client
from app.config import Settings, get_settings
from app.logging_config import configure_logging
from db.engine import create_engine
from db.seed import TENANTS, seed_id
from db.session import create_session_factory
from services.policies import IngestedPolicy, ingest_policy, load_corpus

CORPUS = Path(__file__).resolve().parent / "policies"

logger = structlog.get_logger("db.load_policies")


async def load_policies(
    sessions: async_sessionmaker[AsyncSession], embedder: Embedder, directory: Path = CORPUS
) -> list[IngestedPolicy]:
    """Every file into every seeded tenant, oldest version first."""
    documents = load_corpus(directory)
    return [
        await ingest_policy(sessions, seed_id(slug), document, embedder)
        for slug in TENANTS
        for document in documents
    ]


async def main(settings: Settings) -> None:
    if settings.env == "prod":
        # Production policies are uploaded by support staff through POST /admin/policies.
        # Checked before logging is set up, so the test of this refusal leaves the test
        # run's logging alone.
        raise SystemExit("Refusing to load demo policies: ENV=prod")
    configure_logging(level=settings.log_level, json_logs=settings.env != "dev")
    engine = create_engine(settings, application_name="order-ops-load-policies")
    client = create_openai_client(settings)
    try:
        embedder = OpenAIEmbedder(client, settings.openai_embedding_model)
        results = await load_policies(create_session_factory(engine), embedder)
    finally:
        await client.close()
        await engine.dispose()
    logger.info(
        "policies_loaded",
        created=sum(result.created for result in results),
        unchanged=sum(not result.created for result in results),
        chunks=sum(result.chunks for result in results),
    )


if __name__ == "__main__":
    asyncio.run(main(get_settings()))
