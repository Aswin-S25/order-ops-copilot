"""A labelled check of policy search: does the policy that answers each question come back
in the top three?

`uv run python -m evals.retrieval` asks the dev database with the real embedding model
(load the corpus first: `uv run python -m db.load_policies`). The tests ask the same
questions with the fake embedder, which only knows shared words.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import structlog

from agent.llm_gateway import OpenAIEmbedder, create_openai_client
from app.config import Settings, get_settings
from app.logging_config import configure_logging
from db.engine import create_engine
from db.seed import seed_id
from db.session import create_session_factory
from services.retrieval import Passage, search_policies

TOP = 3

logger = structlog.get_logger("evals.retrieval")

# Worded the way a buyer would ask, not copied from the policies.
QUESTIONS: tuple[tuple[str, str], ...] = (
    ("How many days after delivery can I still ask for a refund?", "returns-and-refunds"),
    ("Can I get back only part of what I paid?", "returns-and-refunds"),
    ("I want to cancel an order that has not shipped yet", "cancellations"),
    ("My item arrived damaged, what should I do?", "damaged-or-wrong-items"),
    ("You sent me a different item from the one I ordered", "damaged-or-wrong-items"),
    ("When does a late parcel count as lost?", "lost-and-late-parcels"),
    ("One parcel of my order arrived but the other is missing", "lost-and-late-parcels"),
    ("Can I send back swimwear I did not like?", "non-returnable-items"),
    ("How long until the refund shows on my card?", "refund-processing"),
    ("Who approves a refund before it is paid?", "refund-processing"),
    ("Someone asked for my one-time code. Was that you?", "account-and-contact"),
    ("Why did my estimated delivery date change?", "shipping-and-delivery"),
)

Search = Callable[[str], Awaitable[list[Passage]]]


@dataclass
class Report:
    total: int = 0
    misses: list[tuple[str, str, list[str]]] = field(default_factory=list)

    @property
    def hits(self) -> int:
        return self.total - len(self.misses)


async def evaluate(search: Search) -> Report:
    report = Report()
    for question, expected in QUESTIONS:
        found = [passage.slug for passage in await search(question)]
        report.total += 1
        if expected not in found:
            report.misses.append((question, expected, found))
    return report


async def main(settings: Settings) -> None:
    configure_logging(level=settings.log_level, json_logs=settings.env != "dev")
    engine = create_engine(settings, application_name="order-ops-eval-retrieval")
    client = create_openai_client(settings)
    try:
        sessions = create_session_factory(engine)
        embedder = OpenAIEmbedder(client, settings.openai_embedding_model)
        tenant_id, now = seed_id("alpha-market"), datetime.now(UTC)
        report = await evaluate(
            lambda question: search_policies(
                sessions, tenant_id, question, embedder, now=now, limit=TOP
            )
        )
    finally:
        await client.close()
        await engine.dispose()
    for question, expected, found in report.misses:
        logger.warning("retrieval_miss", question=question, expected=expected, found=found)
    logger.info("retrieval_checked", hits=report.hits, total=report.total, top=TOP)


if __name__ == "__main__":
    asyncio.run(main(get_settings()))
