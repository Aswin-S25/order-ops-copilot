"""A run's progress as it happens: one Redis stream per run, read back as Server-Sent Events.

Events are hints for a live view, never the record: Postgres holds the run and its steps.
Publishing is best effort, so a Redis outage costs a client some progress lines, never a
result. A stream that ends without its last event is completed from the run's row, so every
run a client follows ends with its stop reason.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import AuthContext
from db.models import RunStatus, StopReason
from db.session import tenant_session
from services import runs

KEEP_FOR = timedelta(hours=24)  # long enough to reconnect and replay; then Redis drops it
MAX_EVENTS = 1_000  # a run's stream is trimmed beyond this (approximately)
TERMINAL = frozenset({"run.completed", "run.failed"})
ENDED = frozenset({RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED})

logger = structlog.get_logger("app.events")


def stream_key(run_id: uuid.UUID) -> str:
    return f"run:{run_id}:events"


def ending(
    run_id: uuid.UUID, status: RunStatus, stop_reason: StopReason | None, error_code: str | None
) -> tuple[str, dict[str, Any]]:
    """The last event of a run. Never the answer: support may follow a run, not read the chat."""
    data = {"run_id": str(run_id), "status": status, "stop_reason": stop_reason}
    if status is RunStatus.FAILED:
        return "run.failed", data | {"error_code": error_code}
    return "run.completed", data


class RunEvents:
    """Publishes one run's events (the loop's Events sink, and the worker's)."""

    def __init__(self, redis: Redis, run_id: uuid.UUID) -> None:
        self.redis = redis
        self.run_id = run_id

    async def publish(self, event: str, **data: Any) -> None:
        key = stream_key(self.run_id)
        fields = {"event": event, "data": json.dumps({"run_id": str(self.run_id), **data})}
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.xadd(key, fields, maxlen=MAX_EVENTS, approximate=True)
                pipe.expire(key, KEEP_FOR)
                await pipe.execute()
        except RedisError as error:
            logger.warning(
                "event_lost", run_id=str(self.run_id), lost=event, error=type(error).__name__
            )


def sse(event: str, data: str, entry_id: str | None = None) -> str:
    """One Server-Sent Event. `data` is compact JSON: it never holds a line break."""
    head = f"id: {entry_id}\n" if entry_id is not None else ""
    return f"{head}event: {event}\ndata: {data}\n\n"


async def ended(
    sessions: async_sessionmaker[AsyncSession], auth: AuthContext, run_id: uuid.UUID
) -> str | None:
    """The run's last event from its row, once it has ended; None while it still runs."""
    async with tenant_session(sessions, auth.tenant_id) as session:
        view = await runs.get_run(session, auth, run_id)
    if view is None or view.run.status not in ENDED:
        return None
    event, data = ending(run_id, view.run.status, view.run.stop_reason, view.run.error_code)
    return sse(event, json.dumps(data))


async def follow(
    redis: Redis,
    sessions: async_sessionmaker[AsyncSession],
    auth: AuthContext,
    run_id: uuid.UUID,
    *,
    after: str | None,
    block_ms: int = 2_000,  # below the Redis client's 5 s socket timeout
    max_seconds: float = 600,
) -> AsyncIterator[str]:
    """The run's events after `after` (a Last-Event-ID), then new ones until the run ends.

    Between events it sends a comment, which keeps proxies from closing an idle connection
    and lets the server notice a client that has gone. After `max_seconds` it stops; the
    client reconnects with the last id it saw.
    """
    last = after or "0-0"
    stop_at = asyncio.get_running_loop().time() + max_seconds
    while asyncio.get_running_loop().time() < stop_at:
        response = await redis.xread({stream_key(run_id): last}, block=block_ms)
        entries = [entry for _, stream_entries in response for entry in stream_entries]
        for entry_id, fields in entries:
            last = entry_id.decode()
            event = fields[b"event"].decode()
            yield sse(event, fields[b"data"].decode(), last)
            if event in TERMINAL:
                return
        if not entries:
            # Nothing new: perhaps the run ended and its last event was lost, or Redis was
            # flushed. The row says for sure.
            last_event = await ended(sessions, auth, run_id)
            if last_event is not None:
                yield last_event
                return
            yield ": keep-alive\n\n"
