from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TypedDict

import structlog
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from agent.llm_gateway import Embedder, OpenAIEmbedder, create_openai_client
from app.config import Settings
from app.redis_client import create_redis
from db.engine import create_engine
from db.session import create_session_factory

logger = structlog.get_logger("app.lifespan")


class AppState(TypedDict):
    settings: Settings
    db_engine: AsyncEngine
    db_sessions: async_sessionmaker[AsyncSession]
    redis: Redis
    embedder: Embedder


def make_lifespan(settings: Settings) -> Callable[[FastAPI], AbstractAsyncContextManager[AppState]]:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[AppState]:
        engine = create_engine(settings)
        redis = create_redis(settings)
        openai_client = create_openai_client(settings)
        logger.info("startup_completed", env=settings.env)
        try:
            yield {
                "settings": settings,
                "db_engine": engine,
                "db_sessions": create_session_factory(engine),
                "redis": redis,
                "embedder": OpenAIEmbedder(openai_client, settings.openai_embedding_model),
            }
        finally:
            await redis.aclose()
            await engine.dispose()
            await openai_client.close()
            logger.info("shutdown_completed")

    return lifespan
