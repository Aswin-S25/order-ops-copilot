"""Rank fusion, query words and input checks, without a database."""

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
import structlog

from agent.llm_gateway import LLMError
from db.load_policies import main as load_policies_main
from db.seed import seed_id
from services.retrieval import (
    CANDIDATES,
    MAX_TERMS,
    RRF_K,
    fuse,
    search_policies,
    search_terms,
)
from tests.support import FakeEmbedder, make_settings

NOW = datetime(2026, 12, 3, tzinfo=UTC)


def test_the_agreed_values() -> None:
    assert (RRF_K, CANDIDATES) == (60, 20)


def test_an_item_both_rankings_found_beats_the_top_of_just_one() -> None:
    fused = fuse(["a", "b"], ["b", "c"])
    assert fused == [
        ("b", pytest.approx(1 / 62 + 1 / 61)),
        ("a", pytest.approx(1 / 61)),
        ("c", pytest.approx(1 / 62)),
    ]


def test_only_positions_count_and_k_sets_how_much() -> None:
    assert fuse(["a", "b", "c"], k=0) == [("a", 1.0), ("b", 0.5), ("c", pytest.approx(1 / 3))]


def test_equal_scores_keep_the_order_first_seen() -> None:
    assert [item for item, _ in fuse(["a"], ["b"])] == ["a", "b"]
    assert [item for item, _ in fuse(["b"], ["a"])] == ["b", "a"]


def test_nothing_to_fuse() -> None:
    assert fuse([], []) == []


@pytest.mark.parametrize(
    ("query", "terms"),
    [
        pytest.param("Refund for ORD-1001?", ["refund", "for", "ord", "1001"], id="punctuation"),
        pytest.param('refund -"damaged" OR (x)', ["refund", "damaged", "or", "x"], id="syntax"),
        pytest.param("snake_case", ["snake", "case"], id="underscore"),
        pytest.param("?!", [], id="no-words"),
    ],
)
def test_only_words_reach_the_keyword_search(query: str, terms: list[str]) -> None:
    assert search_terms(query) == terms


def test_long_queries_are_cut_to_the_first_words() -> None:
    assert search_terms(" ".join(f"w{i}" for i in range(100))) == [
        f"w{i}" for i in range(MAX_TERMS)
    ]


def search(query: str, embedder: FakeEmbedder, **options: Any) -> Any:
    # No database is reached: every case here fails before a session would open.
    sessions: Any = None
    return asyncio.run(
        search_policies(sessions, seed_id("alpha-market"), query, embedder, now=NOW, **options)
    )


@pytest.mark.parametrize(
    ("query", "options"),
    [
        pytest.param("   ", {}, id="blank"),
        pytest.param("x" * 501, {}, id="too-long"),
        pytest.param("returns", {"limit": 0}, id="limit-0"),
        pytest.param("returns", {"limit": 11}, id="limit-11"),
    ],
)
def test_bad_input_is_refused_before_anything_is_embedded(
    query: str, options: dict[str, Any]
) -> None:
    embedder = FakeEmbedder()
    with pytest.raises(ValueError):
        search(query, embedder, **options)
    assert embedder.calls == []


def test_the_query_is_embedded_trimmed() -> None:
    embedder = FakeEmbedder(failing=True)
    with pytest.raises(LLMError):
        search("  returns  ", embedder)
    assert embedder.calls == [["returns"]]


class WrongCount(FakeEmbedder):
    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [*await super().embed(texts), *await super().embed(texts)]


def test_an_embedder_answering_with_the_wrong_count_is_a_bad_response() -> None:
    with pytest.raises(LLMError) as error:
        search("returns", WrongCount())
    assert error.value.code == "BAD_RESPONSE"


@pytest.mark.security
def test_the_demo_policy_loader_refuses_production_before_connecting() -> None:
    logging_before = structlog.get_config()
    with pytest.raises(SystemExit, match="ENV=prod"):
        asyncio.run(load_policies_main(make_settings(env="prod")))
    assert structlog.get_config() == logging_before  # refused before setting up logging
