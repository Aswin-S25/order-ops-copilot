"""The ledger's pure helpers; the ledger itself is tested on the database."""

from datetime import UTC, datetime, timedelta

import pytest

from agent.ledger import latency_ms, stored_args

START = datetime(2026, 12, 4, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [(timedelta(0), 0), (timedelta(milliseconds=1499.6), 1500), (timedelta(seconds=61), 61_000)],
)
def test_latency_is_in_whole_milliseconds(elapsed: timedelta, expected: int) -> None:
    assert latency_ms(START, START + elapsed) == expected


@pytest.mark.parametrize(
    ("arguments", "stored"),
    [
        ('{"order_number": "ORD-1001"}', {"order_number": "ORD-1001"}),
        ("{not json", {"unparsed": "{not json"}),
        ('"a string"', {"unparsed": '"a string"'}),
        ("null", {"unparsed": "null"}),
    ],
)
def test_arguments_are_kept_as_an_object_or_as_their_text(
    arguments: str, stored: dict[str, str]
) -> None:
    assert stored_args(arguments) == stored
