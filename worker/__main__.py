"""Run one worker: `uv run python -m worker`. Stop it with Ctrl-C; its run resumes elsewhere."""

import asyncio
import contextlib
import os
import socket
import uuid

import structlog

from agent.llm_gateway import OpenAIEmbedder, OpenAIModel, create_openai_client
from app.config import Settings, get_settings
from app.logging_config import configure_logging
from app.redis_client import create_redis
from db.engine import create_engine
from db.session import create_session_factory
from services.carrier import CarrierClient, carrier_http
from services.email import LoggingMailer
from worker.jobs import dispatch_emails, every, reconcile
from worker.worker import Worker

logger = structlog.get_logger("worker")


async def main(settings: Settings) -> None:
    configure_logging(level=settings.log_level, json_logs=settings.env != "dev")
    engine = create_engine(settings, application_name="order-ops-worker")
    redis = create_redis(settings)
    client = create_openai_client(settings)
    http = carrier_http(settings.carrier_base_url)  # one client for the worker's lifetime
    # Unique per process: a restarted worker must not inherit the jobs of the one before.
    name = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    sessions = create_session_factory(engine)
    mailer = LoggingMailer()  # dev: no provider yet
    worker = Worker(
        name=name,
        redis=redis,
        sessions=sessions,
        model_for=lambda model: OpenAIModel(client, model, settings.openai_reasoning_effort),
        embedder=OpenAIEmbedder(client, settings.openai_embedding_model),
        carrier=CarrierClient(http),
    )
    logger.info("worker_started", worker=name)
    try:
        # One fails, all stop: none of them raises, so this ends only when the worker does.
        async with asyncio.TaskGroup() as group:
            group.create_task(worker.run_forever())
            group.create_task(every(15, "reconcile", lambda: reconcile(sessions, redis)))
            group.create_task(
                every(5, "dispatch_emails", lambda: dispatch_emails(sessions, mailer))
            )
    finally:
        await http.aclose()
        await client.close()
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main(get_settings()))
