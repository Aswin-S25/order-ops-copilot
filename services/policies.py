"""Policy documents: versioned, cut into chunks and embedded for retrieval (OD-7).

A version is never edited. Uploading a changed document adds the next version, and
uploading an unchanged one changes nothing, so ingestion can be repeated safely.
"""

import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.llm_gateway import Embedder, LLMError
from db.models import PolicyChunk, PolicyDocument
from db.session import tenant_session
from services.keys import sha256_hex

CHUNK_LIMIT = 1200
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
FRONT_MATTER_KEYS = {"slug", "title", "effective_from"}


class PolicyDocumentIn(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{2,62}$")
    title: str = Field(min_length=1, max_length=200)
    effective_from: AwareDatetime
    content: str = Field(min_length=1, max_length=50_000)


@dataclass(frozen=True)
class IngestedPolicy:
    document_id: uuid.UUID
    slug: str
    version: int
    chunks: int
    created: bool


def sections(content: str) -> list[tuple[str | None, str]]:
    found: list[tuple[str | None, list[str]]] = [(None, [])]
    for line in content.splitlines():
        match = HEADING.match(line)
        if match:
            found.append((match.group(1), []))
        else:
            found[-1][1].append(line)
    return [
        (heading, "\n".join(lines).strip()) for heading, lines in found if "".join(lines).strip()
    ]


def pieces(text: str, size: int) -> Iterator[str]:
    """Paragraphs no longer than `size`; a longer paragraph is split between words."""
    for paragraph in re.split(r"\n\s*\n", text):
        paragraph = paragraph.strip()
        if len(paragraph) <= size:
            yield paragraph
            continue
        line = ""
        for word in paragraph.split():
            for part in (word[i : i + size] for i in range(0, len(word), size)):
                if line and len(line) + 1 + len(part) > size:
                    yield line
                    line = ""
                line = f"{line} {part}" if line else part
        if line:
            yield line


def chunk_policy(title: str, content: str, *, limit: int = CHUNK_LIMIT) -> list[str]:
    """Chunks of at most `limit` characters that never mix two sections.

    Each starts with the document title and its section heading, so a chunk found on its
    own still says which policy and which part of it it comes from.
    """
    chunks: list[str] = []
    for heading, body in sections(content):
        prefix = f"{title} — {heading[:100]}\n\n" if heading else f"{title}\n\n"
        room = limit - len(prefix)
        current = ""
        for piece in pieces(body, room):
            joined = f"{current}\n\n{piece}" if current else piece
            if len(joined) <= room:
                current = joined
            else:
                chunks.append(prefix + current)
                current = piece
        if current:
            chunks.append(prefix + current)
    return chunks


def parse_policy_file(text: str) -> PolicyDocumentIn:
    """A Markdown file that starts with `---`, `key: value` lines for slug, title and
    effective_from, and `---`, followed by the policy text."""
    lines = text.splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError("a policy file starts with a --- front matter block")
    end = lines.index("---", 1)
    fields = dict(line.split(": ", 1) for line in lines[1:end])
    if set(fields) != FRONT_MATTER_KEYS:
        raise ValueError(f"front matter must have exactly {sorted(FRONT_MATTER_KEYS)}")
    return PolicyDocumentIn(**fields, content="\n".join(lines[end + 1 :]).strip())


def load_corpus(directory: Path) -> list[PolicyDocumentIn]:
    """Every policy file in the directory, oldest effective date first (so versions ingest
    in the order they were published)."""
    documents = [parse_policy_file(path.read_text()) for path in sorted(directory.glob("*.md"))]
    return sorted(documents, key=lambda document: (document.effective_from, document.slug))


async def latest_version(
    session: AsyncSession, tenant_id: uuid.UUID, slug: str
) -> PolicyDocument | None:
    return await session.scalar(
        select(PolicyDocument)
        .where(PolicyDocument.tenant_id == tenant_id, PolicyDocument.slug == slug)
        .order_by(PolicyDocument.version.desc())
        .limit(1)
    )


async def same_version(
    session: AsyncSession, tenant_id: uuid.UUID, document: PolicyDocumentIn, digest: str
) -> PolicyDocument | None:
    """A stored version, of any age, with the same text, title and effective date."""
    return await session.scalar(
        select(PolicyDocument)
        .where(
            PolicyDocument.tenant_id == tenant_id,
            PolicyDocument.slug == document.slug,
            PolicyDocument.content_sha256 == digest,
            PolicyDocument.title == document.title,
            PolicyDocument.effective_from == document.effective_from,
        )
        .order_by(PolicyDocument.version)
        .limit(1)
    )


def unchanged(stored: PolicyDocument) -> IngestedPolicy:
    return IngestedPolicy(stored.id, stored.slug, stored.version, chunks=0, created=False)


async def ingest_policy(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    document: PolicyDocumentIn,
    embedder: Embedder,
) -> IngestedPolicy:
    """Store the document as the slug's next version, unless that exact version is stored.

    Older versions count too: loading a corpus that holds v1 and v2 a second time must not
    store v1 again as v3.

    Raises LLMError, having written nothing, when the embeddings cannot be made.
    """
    digest = sha256_hex(document.content)
    async with tenant_session(sessions, tenant_id) as session:
        existing = await same_version(session, tenant_id, document, digest)
        if existing is not None:
            return unchanged(existing)  # no embedding call at all

    # No transaction is open while the embeddings are made (Step 3.5: never hold a
    # connection across a network call).
    chunks = chunk_policy(document.title, document.content)
    vectors = await embedder.embed(chunks)
    if len(vectors) != len(chunks):
        raise LLMError("BAD_RESPONSE")

    async with tenant_session(sessions, tenant_id) as session:
        # A version that does not exist yet has no row to lock, so lock its name instead:
        # concurrent uploads of one slug wait here, then see each other's version.
        await session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(f"policy:{tenant_id}:{document.slug}", 0)
                )
            )
        )
        existing = await same_version(session, tenant_id, document, digest)
        if existing is not None:
            return unchanged(existing)
        latest = await latest_version(session, tenant_id, document.slug)
        version = PolicyDocument(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            slug=document.slug,
            title=document.title,
            version=latest.version + 1 if latest is not None else 1,
            effective_from=document.effective_from,
            content_sha256=digest,
        )
        session.add(version)
        await session.flush()  # the document row first: the chunks reference it
        session.add_all(
            PolicyChunk(
                tenant_id=tenant_id,
                document_id=version.id,
                ordinal=ordinal,
                content=content,
                embedding=vector,
            )
            for ordinal, (content, vector) in enumerate(zip(chunks, vectors, strict=True))
        )
        return IngestedPolicy(version.id, version.slug, version.version, len(chunks), created=True)
