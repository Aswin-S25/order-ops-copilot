"""Chunking, the policy file format and the shipped corpus, without a database."""

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from services.policies import (
    CHUNK_LIMIT,
    PolicyDocumentIn,
    chunk_policy,
    load_corpus,
    parse_policy_file,
)

CORPUS = Path(__file__).resolve().parents[2] / "db" / "policies"
ARGS = {
    "slug": "returns-and-refunds",
    "title": "Returns",
    "effective_from": "2026-01-01T00:00:00+05:30",
    "content": "Text.",
}


def words(text: str) -> list[str]:
    return text.split()


def body_of(chunk: str) -> str:
    return chunk.split("\n\n", 1)[1]  # drop the "Title — Heading" line


def test_chunks_carry_their_title_and_section_and_never_mix_sections() -> None:
    content = "Intro text.\n\n# Window\n\nThirty days.\n\n## Proof\n\nPhotos help."
    assert chunk_policy("Returns", content) == [
        "Returns\n\nIntro text.",
        "Returns — Window\n\nThirty days.",
        "Returns — Proof\n\nPhotos help.",
    ]


def test_paragraphs_of_one_section_share_a_chunk_while_they_fit() -> None:
    content = "# Window\n\nFirst.\n\nSecond.\n\n" + "x" * 50
    chunks = chunk_policy("T", content, limit=40)
    assert chunks == [
        "T — Window\n\nFirst.\n\nSecond.",
        "T — Window\n\n" + "x" * 28,  # 40 minus the 12-character heading line
        "T — Window\n\n" + "x" * 22,
    ]


def test_a_long_paragraph_is_split_between_words_and_nothing_is_lost() -> None:
    paragraph = " ".join(f"word{i}" for i in range(400))
    chunks = chunk_policy("Title", f"# Section\n\n{paragraph}", limit=200)

    assert len(chunks) > 1
    assert all(len(chunk) <= 200 for chunk in chunks)
    assert [w for chunk in chunks for w in words(body_of(chunk))] == words(paragraph)


def test_empty_sections_make_no_chunks() -> None:
    assert chunk_policy("T", "# Empty\n\n\n# Full\n\nText.") == ["T — Full\n\nText."]


def test_the_policy_file_format() -> None:
    document = parse_policy_file(
        "---\nslug: refund-processing\ntitle: Refunds\neffective_from: 2026-01-01T00:00:00Z\n---\n"
        "# Timing\n\nFive days.\n"
    )
    assert document == PolicyDocumentIn(
        slug="refund-processing",
        title="Refunds",
        effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        content="# Timing\n\nFive days.",
    )


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("# No front matter\n", id="no-front-matter"),
        pytest.param("---\nslug: abc\ntitle: T\n---\nx", id="missing-key"),
        pytest.param(
            "---\nslug: abc\ntitle: T\neffective_from: 2026-01-01T00:00:00Z\nowner: x\n---\nx",
            id="unknown-key",
        ),
        pytest.param(
            "---\nslug: abc\ntitle: T\neffective_from: 2026-01-01T00:00:00Z\nx", id="unclosed"
        ),
    ],
)
def test_a_malformed_policy_file_is_refused(text: str) -> None:
    with pytest.raises(ValueError):
        parse_policy_file(text)


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"slug": "Returns"}, id="uppercase-slug"),
        pytest.param({"slug": "ab"}, id="short-slug"),
        pytest.param({"effective_from": "2026-01-01T00:00:00"}, id="naive-date"),
        pytest.param({"content": ""}, id="empty"),
        pytest.param({"content": "x" * 50_001}, id="too-long"),
        pytest.param({"tenant_id": "00000000-0000-0000-0000-000000000001"}, id="tenant-id"),
    ],
)
def test_a_malformed_upload_is_rejected(changed: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        PolicyDocumentIn.model_validate({**ARGS, **changed})


def test_versions_load_oldest_first_whatever_the_file_names(tmp_path: Path) -> None:
    def write(name: str, year: int) -> None:
        front_matter = f"slug: returns\ntitle: Returns\neffective_from: {year}-01-01T00:00:00Z"
        (tmp_path / name).write_text(f"---\n{front_matter}\n---\nv{year}")

    write("a-newer.md", 2026)
    write("b-older.md", 2025)
    assert [document.content for document in load_corpus(tmp_path)] == ["v2025", "v2026"]


def test_the_corpus_has_a_superseded_version_and_an_informal_conflict() -> None:
    corpus = load_corpus(CORPUS)
    slugs = [document.slug for document in corpus]

    assert len(corpus) == 10
    assert len(set(slugs)) == 9  # returns-and-refunds comes in two versions
    # Oldest first, so ingestion numbers the versions in the order they were published.
    returns = [d for d in corpus if d.slug == "returns-and-refunds"]
    assert [d.effective_from.year for d in returns] == [2025, 2026]
    assert "15 days" in returns[0].content and "30 days" in returns[1].content
    assert (
        "official policy applies"
        in next(d for d in corpus if d.slug == "seller-faq-legacy").content
    )


def test_the_corpus_agrees_with_the_rules_the_code_enforces() -> None:
    # The refund rules of Step 3.2 and the email rule of Step 3.4, as the policies state them.
    current = {d.slug: d.content for d in load_corpus(CORPUS)}  # later versions overwrite
    assert "within 30 days of delivery" in current["returns-and-refunds"]
    assert re.search(
        r"three full days after its estimated delivery", current["lost-and-late-parcels"]
    )
    assert "can never approve it themselves" in current["refund-processing"]
    assert "never to addresses outside the marketplace" in current["account-and-contact"]


def test_every_corpus_chunk_fits_the_schema() -> None:
    for document in load_corpus(CORPUS):
        chunks = chunk_policy(document.title, document.content)
        assert chunks
        assert all(1 <= len(chunk) <= CHUNK_LIMIT for chunk in chunks)
