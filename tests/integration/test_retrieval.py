"""Hybrid policy search against real rows: versions, tenants, both rankings, the HNSW index."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db.engine import create_engine
from db.load_policies import load_policies
from db.seed import seed_id
from db.session import SET_TENANT, create_session_factory, tenant_session
from evals.retrieval import QUESTIONS, TOP, evaluate
from services.policies import PolicyDocumentIn, ingest_policy
from services.retrieval import (
    CANDIDATES,
    Passage,
    by_meaning,
    current_documents,
    find_passages,
    search_policies,
)
from tests.support import (
    FakeEmbedder,
    integration_settings,
    query_as_tenant,
    seed_test_database,
    word_vector,
)

pytestmark = pytest.mark.integration

ALPHA, BETA = seed_id("alpha-market"), seed_id("beta-bazaar")
NOW = datetime(2026, 12, 3, tzinfo=UTC)
GIFT_WRAPPING = PolicyDocumentIn(
    slug="gift-wrapping",
    title="Gift wrapping",
    effective_from=datetime(2026, 1, 1, tzinfo=UTC),
    content="# Charges\n\nGift wrapping costs 49 INR per item.",
)


@pytest.fixture(autouse=True)
def seeded_test_database() -> None:
    seed_test_database("retrieval-test-password")


def run[T](body: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]]) -> T:
    async def main() -> T:
        engine = create_engine(integration_settings())
        try:
            return await body(create_session_factory(engine))
        finally:
            await engine.dispose()

    return asyncio.run(main())


@pytest.fixture
def corpus() -> None:
    """The shipped policies in both tenants, as the dev loader puts them there."""
    run(lambda sessions: load_policies(sessions, FakeEmbedder()))


def ingest(document: PolicyDocumentIn, tenant: Any = ALPHA) -> None:
    run(lambda sessions: ingest_policy(sessions, tenant, document, FakeEmbedder()))


def search(query: str, tenant: Any = ALPHA, now: datetime = NOW, limit: int = 5) -> list[Passage]:
    return run(
        lambda sessions: search_policies(
            sessions, tenant, query, FakeEmbedder(), now=now, limit=limit
        )
    )


def test_the_loader_fills_every_tenant_once(corpus: None) -> None:
    for tenant in (ALPHA, BETA):
        [(count,)] = query_as_tenant(tenant, "SELECT count(*) FROM policy_documents")
        assert count == 10
    again = run(lambda sessions: load_policies(sessions, FakeEmbedder()))
    assert not any(result.created for result in again)


def test_passages_come_best_first_with_what_a_citation_needs(corpus: None) -> None:
    passages = search("innerwear and swimwear", limit=10)

    assert len(passages) == 10
    assert len({p.chunk_id for p in passages}) == 10
    assert [p.score for p in passages] == sorted((p.score for p in passages), reverse=True)
    best = passages[0]
    assert (best.slug, best.title, best.version) == (
        "non-returnable-items",
        "Non-returnable items",
        1,
    )
    assert best.effective_from == datetime(2025, 12, 31, 18, 30, tzinfo=UTC)
    assert best.content.startswith("Non-returnable items — ")


def test_only_the_current_version_is_ever_searched(corpus: None) -> None:
    old = {
        row.id
        for row in query_as_tenant(
            ALPHA,
            "SELECT c.id FROM policy_chunks c JOIN policy_documents d ON d.id = c.document_id"
            " WHERE d.slug = 'returns-and-refunds' AND d.version = 1",
        )
    }
    assert old  # the superseded version is stored, so the check below means something
    for question, _ in QUESTIONS:
        found = search(question, limit=10)
        assert not {p.chunk_id for p in found} & old
        assert all(p.version == 2 for p in found if p.slug == "returns-and-refunds")


def test_a_new_version_counts_from_its_effective_date(corpus: None) -> None:
    ingest(
        PolicyDocumentIn(
            slug="returns-and-refunds",
            title="Returns and refunds",
            effective_from=datetime(2027, 1, 1, tzinfo=UTC),
            content="# Who can ask for a refund\n\nWithin 45 days of delivery.",
        )
    )

    def versions(now: datetime) -> set[int]:
        found = search("refund days after delivery", now=now, limit=10)
        return {p.version for p in found if p.slug == "returns-and-refunds"}

    assert versions(NOW) == {2}  # published, but not in effect yet
    assert versions(datetime(2027, 1, 2, tzinfo=UTC)) == {3}
    assert versions(datetime(2025, 6, 1, tzinfo=UTC)) == {1}  # what applied back then


def test_with_no_policy_in_effect_there_is_nothing_to_find(corpus: None) -> None:
    assert search("refund", now=datetime(2024, 1, 1, tzinfo=UTC)) == []


@pytest.mark.security
def test_search_never_crosses_tenants(corpus: None) -> None:
    ingest(GIFT_WRAPPING, BETA)

    alpha = search("gift wrapping charges", limit=10)
    beta = search("gift wrapping charges", tenant=BETA, limit=10)

    assert "gift-wrapping" not in {p.slug for p in alpha}
    assert beta[0].slug == "gift-wrapping"
    beta_chunks = {row.id for row in query_as_tenant(BETA, "SELECT id FROM policy_chunks")}
    assert {p.chunk_id for p in alpha}.isdisjoint(beta_chunks)


@pytest.mark.security
def test_a_tenant_without_policies_finds_nothing_even_with_others_loaded() -> None:
    ingest(GIFT_WRAPPING, BETA)
    assert search("gift wrapping charges") == []


@pytest.mark.security
def test_the_explicit_tenant_filter_and_rls_must_both_agree(corpus: None) -> None:
    # A session scoped to alpha, asked for beta's passages: RLS hides beta's rows and the
    # explicit filter hides alpha's, so a mix-up anywhere finds nothing instead of the
    # wrong tenant's policy.
    async def body(sessions: async_sessionmaker[AsyncSession]) -> list[Passage]:
        async with tenant_session(sessions, ALPHA) as session:
            vector = word_vector("refund")
            return await find_passages(session, BETA, "refund", vector, now=NOW, limit=10)

    assert run(body) == []


def test_keywords_bring_in_a_passage_the_vector_points_away_from(corpus: None) -> None:
    async def body(sessions: async_sessionmaker[AsyncSession]) -> list[Passage]:
        async with tenant_session(sessions, ALPHA) as session:
            # The vector's two nearest chunks are both about cancelling; only the
            # keyword ranking knows about swimwear.
            vector = word_vector("cancelled")
            return await find_passages(session, ALPHA, "swimwear", vector, now=NOW, limit=2)

    # Each is first in one ranking (1/61 or more); every other chunk scores at most 1/62.
    # Their order is not fixed: the vector ranking always lists 20 chunks, related or
    # not, so the swimwear chunk sometimes adds a little from it too.
    assert sorted(p.slug for p in run(body)) == ["cancellations", "non-returnable-items"]


def test_the_vector_finds_a_passage_no_keyword_matches(corpus: None) -> None:
    async def body(sessions: async_sessionmaker[AsyncSession]) -> list[Passage]:
        async with tenant_session(sessions, ALPHA) as session:
            vector = word_vector("innerwear swimwear hygiene")
            return await find_passages(session, ALPHA, "xyzzy", vector, now=NOW, limit=3)

    assert run(body)[0].slug == "non-returnable-items"


@pytest.mark.parametrize("query", ["the and of", "?!"])
def test_a_query_with_no_usable_words_still_searches_by_meaning(corpus: None, query: str) -> None:
    assert len(search(query)) == 5


def test_the_tenants_rows_are_found_past_other_tenants_nearer_neighbours(corpus: None) -> None:
    # Beta holds 60 chunks identical to the query. The HNSW index returns the nearest
    # rows of the whole table and RLS filters afterwards, so without an iterative scan
    # alpha's results are lost behind beta's.
    query = "gift wrapping charges"
    content = "\n\n".join(f"# Part {i}\n\n{query}" for i in range(60))
    ingest(GIFT_WRAPPING.model_copy(update={"content": content}), BETA)
    vector = word_vector(query)

    async def body(sessions: async_sessionmaker[AsyncSession]) -> tuple[int, int, int]:
        async with tenant_session(sessions, ALPHA) as session:
            # Make the planner use the index, as it will on a large table, with the
            # smallest candidate list so the effect does not depend on chance.
            for setting in ("enable_seqscan", "enable_sort", "enable_bitmapscan"):
                await session.execute(text(f"SET LOCAL {setting} = off"))
            await session.execute(text("SET LOCAL hnsw.ef_search = 1"))
            ids = list(await current_documents(session, ALPHA, NOW))
            [(plain,)] = await session.execute(
                text(
                    "SELECT count(*) FROM (SELECT id FROM policy_chunks"
                    " WHERE tenant_id = :tenant AND document_id = ANY(:ids)"
                    " ORDER BY embedding <=> CAST(:vector AS vector) LIMIT 20) AS nearest"
                ),
                {"tenant": ALPHA, "ids": ids, "vector": str(vector)},
            )
            [(available,)] = await session.execute(
                text("SELECT count(*) FROM policy_chunks WHERE document_id = ANY(:ids)"),
                {"ids": ids},
            )
            found = await by_meaning(session, ALPHA, ids, vector)
            return plain, available, len(found)

    plain, available, found = run(body)
    assert plain <= 1  # the trap: the index's single candidate, if any, was alpha's
    assert available >= CANDIDATES
    assert found == CANDIDATES


def test_the_session_setting_stays_in_its_transaction(corpus: None) -> None:
    async def body(sessions: async_sessionmaker[AsyncSession]) -> tuple[str, str]:
        async with tenant_session(sessions, ALPHA) as session:
            ids = list(await current_documents(session, ALPHA, NOW))
            await by_meaning(session, ALPHA, ids, word_vector("refund"))
            inside = await session.scalar(text("SHOW hnsw.iterative_scan"))
        async with sessions() as session, session.begin():
            await session.execute(SET_TENANT, {"tenant_id": str(ALPHA)})
            after = await session.scalar(text("SHOW hnsw.iterative_scan"))
        return str(inside), str(after)

    assert run(body) == ("relaxed_order", "off")


def test_the_labelled_questions_with_the_fake_embedder(corpus: None) -> None:
    # The fake embedder knows shared words, not meaning: this guards the plumbing.
    # `python -m evals.retrieval` measures the real model on the same questions.
    report = run(
        lambda sessions: evaluate(
            lambda question: search_policies(
                sessions, ALPHA, question, FakeEmbedder(), now=NOW, limit=TOP
            )
        )
    )
    assert report.total == len(QUESTIONS) == 12
    assert report.misses == []
