import re
import uuid
from collections.abc import Hashable, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.llm_gateway import Embedder, LLMError
from db.models import PolicyChunk, PolicyDocument
from db.session import tenant_session

CANDIDATES = 20
RRF_K = 60
MAX_RESULTS = 10
MAX_QUERY_LENGTH = 500
MAX_TERMS = 32


@dataclass(frozen=True)
class Passage:
    """One chunk of the version in force, with what is needed to cite it."""

    chunk_id: uuid.UUID
    slug: str
    title: str
    version: int
    effective_from: datetime
    content: str
    score: float


def fuse[T: Hashable](*rankings: Sequence[T], k: int = RRF_K) -> list[tuple[T, float]]:
    """Reciprocal rank fusion: every ranking adds 1 / (k + rank) to each item it holds.

    Only positions count, so a cosine distance and a text rank never need to be compared.
    Ties keep the order in which the items were first seen.
    """
    scores: dict[T, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda pair: -pair[1])


def search_terms(query: str) -> list[str]:
    """The query's words: letters and digits only, so nothing typed is read as query syntax."""
    return re.findall(r"[^\W_]+", query.lower())[:MAX_TERMS]


async def current_documents(
    session: AsyncSession, tenant_id: uuid.UUID, now: datetime
) -> dict[uuid.UUID, PolicyDocument]:
    """For each slug, the highest version already in effect at `now`."""
    documents = await session.scalars(
        select(PolicyDocument)
        .where(PolicyDocument.tenant_id == tenant_id, PolicyDocument.effective_from <= now)
        .order_by(PolicyDocument.slug, PolicyDocument.version.desc())
        .ext(distinct_on(PolicyDocument.slug))
    )
    return {document.id: document for document in documents}


async def by_meaning(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    document_ids: Sequence[uuid.UUID],
    vector: Sequence[float],
) -> list[uuid.UUID]:
    """The chunks closest to the query vector, nearest first."""
    # The HNSW index finds neighbours first and applies the WHERE clause after, so most
    # of them can belong to other tenants or old versions. An iterative scan keeps going
    # until enough rows pass the filter.
    await session.execute(select(func.set_config("hnsw.iterative_scan", "relaxed_order", True)))
    distance = PolicyChunk.embedding.cosine_distance(vector)
    rows = await session.execute(
        select(PolicyChunk.id, distance)
        .where(PolicyChunk.tenant_id == tenant_id, PolicyChunk.document_id.in_(document_ids))
        .order_by(distance)
        .limit(CANDIDATES)
    )
    # "relaxed" order can come back slightly out of order: sort the few rows here.
    return [chunk_id for chunk_id, _ in sorted(rows.all(), key=lambda row: (row[1], row[0]))]


async def by_keywords(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    document_ids: Sequence[uuid.UUID],
    words: Sequence[str],
) -> list[uuid.UUID]:
    """The chunks sharing the most query words (after stemming), best first."""
    if not words:
        return []
    # Any one word is enough to match ("or"); chunks with more of them rank higher.
    query = func.websearch_to_tsquery("english", " or ".join(words))
    rank = func.ts_rank_cd(PolicyChunk.tsv, query)
    chunk_ids = await session.scalars(
        select(PolicyChunk.id)
        .where(
            PolicyChunk.tenant_id == tenant_id,
            PolicyChunk.document_id.in_(document_ids),
            PolicyChunk.tsv.bool_op("@@")(query),
        )
        .order_by(rank.desc(), PolicyChunk.id)
        .limit(CANDIDATES)
    )
    return list(chunk_ids)


async def find_passages(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    query: str,
    vector: Sequence[float],
    *,
    now: datetime,
    limit: int,
) -> list[Passage]:
    documents = await current_documents(session, tenant_id, now)
    if not documents:
        return []
    ids = list(documents)
    fused = fuse(
        await by_meaning(session, tenant_id, ids, vector),
        await by_keywords(session, tenant_id, ids, search_terms(query)),
    )[:limit]
    chunks = {
        chunk.id: chunk
        for chunk in await session.scalars(
            select(PolicyChunk).where(
                PolicyChunk.tenant_id == tenant_id,
                PolicyChunk.id.in_([chunk_id for chunk_id, _ in fused]),
            )
        )
    }
    passages = []
    for chunk_id, score in fused:
        chunk = chunks[chunk_id]
        document = documents[chunk.document_id]
        passages.append(
            Passage(
                chunk_id=chunk.id,
                slug=document.slug,
                title=document.title,
                version=document.version,
                effective_from=document.effective_from,
                content=chunk.content,
                score=score,
            )
        )
    return passages


async def search_policies(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    query: str,
    embedder: Embedder,
    *,
    now: datetime,
    limit: int = 5,
) -> list[Passage]:
    """The `limit` passages of the tenant's policies in force at `now` that best answer
    `query`. Raises LLMError when the query cannot be embedded."""
    query = query.strip()
    if not 1 <= len(query) <= MAX_QUERY_LENGTH:
        raise ValueError(f"a query has 1 to {MAX_QUERY_LENGTH} characters")
    if not 1 <= limit <= MAX_RESULTS:
        raise ValueError(f"limit is 1 to {MAX_RESULTS}")
    # Embedded before any transaction opens (Step 3.5: no connection held over the network).
    vectors = await embedder.embed([query])
    if len(vectors) != 1:
        raise LLMError("BAD_RESPONSE")
    async with tenant_session(sessions, tenant_id) as session:
        return await find_passages(session, tenant_id, query, vectors[0], now=now, limit=limit)
