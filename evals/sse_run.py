"""The page's flow over HTTP, against a running API and worker: `python -m evals.sse_run`.

Start both first, each in its own terminal:

    uv run uvicorn app.main:create_app --factory --port 8000
    uv run python -m worker

Seed buyer asha logs in, asks one question and follows GET /runs/{id}/events the way the page
does: with fetch-style streaming and the Bearer header, never a token in a URL (OD-4). Each
event is printed with the time since the question was posted; the first one is the time to
first event. Then the answer is read from the conversation. The worker spends the OpenAI
tokens: a few tenths of a cent. Optional: `--base-url http://127.0.0.1:8000`.
"""

import argparse
import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import structlog

from app.config import Settings, get_settings
from app.logging_config import configure_logging
from db.seed import SeedSettings

QUESTION = "Where is my order ORD-1001, and can I still return it?"
TERMINAL = {"run.completed", "run.failed"}

logger = structlog.get_logger("evals.sse_run")


async def events(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """Server-Sent Events from a streamed response; keep-alive comments are skipped."""
    fields: dict[str, str] = {}
    async for line in response.aiter_lines():
        if line == "":
            if "event" in fields:
                yield {
                    "id": fields.get("id"),
                    "event": fields["event"],
                    **json.loads(fields["data"]),
                }
            fields = {}
        elif not line.startswith(":"):
            name, _, value = line.partition(": ")
            fields[name] = value


async def main(settings: Settings, base_url: str) -> None:
    configure_logging(level=settings.log_level, json_logs=settings.env != "dev")
    if settings.env == "prod":
        raise SystemExit("Refusing to log in as a seeded demo user: ENV=prod")
    password = SeedSettings().seed_user_password.get_secret_value()
    async with httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(30.0)) as http:
        login = await http.post(
            "/auth/login",
            json={"tenant_slug": "alpha-market", "email": "asha@example.com", "password": password},
        )
        login.raise_for_status()
        auth = {"Authorization": f"Bearer {login.json()['access_token']}"}
        conversation = (await http.post("/conversations", headers=auth)).json()["id"]

        asked = time.perf_counter()
        posted = await http.post(
            f"/conversations/{conversation}/messages", headers=auth, json={"content": QUESTION}
        )
        posted.raise_for_status()
        run_id = posted.json()["run_id"]

        first_event_ms: int | None = None
        last: dict[str, Any] = {}
        timeline: list[str] = []
        async with http.stream("GET", f"/runs/{run_id}/events", headers=auth) as stream:
            stream.raise_for_status()
            async for event in events(stream):
                at_ms = round((time.perf_counter() - asked) * 1000)
                first_event_ms = at_ms if first_event_ms is None else first_event_ms
                timeline.append(f"{at_ms} ms {event['event']} {event.get('tool', '')}".rstrip())
                last = event
                if event["event"] in TERMINAL:
                    break
        total_ms = round((time.perf_counter() - asked) * 1000)

        messages = (await http.get(f"/conversations/{conversation}/messages", headers=auth)).json()[
            "messages"
        ]
    answer = next(
        (m["content"] for m in messages if m["run_id"] == run_id and m["role"] == "assistant"),
        None,
    )
    logger.info(
        "sse_run",
        run_id=run_id,
        time_to_first_event_ms=first_event_ms,
        total_ms=total_ms,
        events=len(timeline),
        ended_with=last.get("event"),
        stop_reason=last.get("stop_reason"),
        error_code=last.get("error_code"),
    )
    logger.info("sse_timeline", timeline=timeline)
    logger.info("sse_answer", answer=answer)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    asyncio.run(main(get_settings(), parser.parse_args().base_url))
