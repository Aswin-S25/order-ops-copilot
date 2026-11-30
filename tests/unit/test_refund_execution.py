"""The approval and idempotency keys, the refund arguments and the execution-time check."""

import hashlib
import uuid
from typing import Any

import pytest
from pydantic import ValidationError

from db.models import RefundReason
from services.keys import args_hash, canonical_json, idempotency_key
from services.refunds import (
    CREATE_REFUND,
    Eligibility,
    Ineligibility,
    RefundRefused,
    RefundRequest,
    Refusal,
    check_request,
)

RUN = uuid.UUID(int=1)
ORDER = uuid.UUID(int=2)
ARGS = {"order_id": str(ORDER), "amount_minor": 500_00, "currency": "INR", "reason": "damaged"}


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_the_keys_are_exactly_the_documented_hashes() -> None:
    # Stored approvals and refunds hold these values: changing the formula orphans them.
    assert args_hash(CREATE_REFUND, ARGS, RUN, "call_1") == sha256(
        '["create_refund",{"amount_minor":50000,"currency":"INR",'
        '"order_id":"00000000-0000-0000-0000-000000000002","reason":"damaged"},'
        '"00000000-0000-0000-0000-000000000001","call_1"]'
    )
    assert idempotency_key(RUN, "call_1") == sha256(
        '["00000000-0000-0000-0000-000000000001","call_1"]'
    )


def test_the_same_arguments_in_another_order_hash_the_same() -> None:
    assert canonical_json({"b": 1, "a": "₹"}) == '{"a":"₹","b":1}'
    reordered = dict(reversed(ARGS.items()))
    assert args_hash(CREATE_REFUND, reordered, RUN, "call_1") == args_hash(
        CREATE_REFUND, ARGS, RUN, "call_1"
    )


@pytest.mark.parametrize(
    ("tool_name", "args", "run_id", "call_id"),
    [
        pytest.param("send_email", ARGS, RUN, "call_1", id="tool"),
        pytest.param(CREATE_REFUND, {**ARGS, "amount_minor": 500_01}, RUN, "call_1", id="args"),
        pytest.param(CREATE_REFUND, ARGS, uuid.UUID(int=3), "call_1", id="run"),
        pytest.param(CREATE_REFUND, ARGS, RUN, "call_2", id="call"),
    ],
)
def test_changing_anything_bound_changes_the_hash(
    tool_name: str, args: dict[str, Any], run_id: uuid.UUID, call_id: str
) -> None:
    assert args_hash(tool_name, args, run_id, call_id) != args_hash(
        CREATE_REFUND, ARGS, RUN, "call_1"
    )


def test_the_idempotency_key_belongs_to_one_call() -> None:
    keys = {idempotency_key(RUN, "call_1"), idempotency_key(RUN, "call_2")}
    keys.add(idempotency_key(uuid.UUID(int=3), "call_1"))
    assert len(keys) == 3


def test_refund_arguments_round_trip_to_what_is_hashed() -> None:
    assert RefundRequest.model_validate(ARGS).model_dump(mode="json") == ARGS


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"amount_minor": 0}, id="zero"),
        pytest.param({"amount_minor": -100}, id="negative"),
        pytest.param({"amount_minor": 500.5}, id="float"),
        pytest.param({"amount_minor": "50000"}, id="string"),
        pytest.param({"amount_minor": True}, id="bool"),
        pytest.param({"currency": "inr"}, id="lowercase-currency"),
        pytest.param({"reason": "goodwill"}, id="unknown-reason"),
        pytest.param({"order_id": "ORD-1001"}, id="order-number-not-id"),
        # Identity comes from the run, never from the call's arguments (ADR-0005).
        pytest.param({"tenant_id": str(uuid.uuid4())}, id="tenant-id"),
        pytest.param({"requested_by": str(uuid.uuid4())}, id="requested-by"),
    ],
)
def test_malformed_refund_arguments_are_rejected(changed: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RefundRequest.model_validate({**ARGS, **changed})


ELIGIBLE = Eligibility(None, (RefundReason.DAMAGED, RefundReason.OTHER), 1_000_00, "INR")


def refund_request(**changed: Any) -> RefundRequest:
    return RefundRequest.model_validate({**ARGS, "amount_minor": 1_000_00, **changed})


def test_the_whole_remainder_may_be_refunded() -> None:
    check_request(ELIGIBLE, refund_request())


@pytest.mark.parametrize(
    ("eligibility", "request_", "expected"),
    [
        pytest.param(
            Eligibility(Ineligibility.FULLY_REFUNDED, (), 0, "INR"),
            refund_request(),
            (Refusal.NOT_ELIGIBLE, "FULLY_REFUNDED"),
            id="not-eligible",
        ),
        pytest.param(
            ELIGIBLE,
            refund_request(currency="USD"),
            (Refusal.CURRENCY_MISMATCH, None),
            id="currency",
        ),
        pytest.param(
            ELIGIBLE,
            refund_request(reason="not_delivered"),
            (Refusal.REASON_NOT_ALLOWED, None),
            id="reason",
        ),
        pytest.param(
            ELIGIBLE,
            refund_request(amount_minor=1_000_01),
            (Refusal.EXCEEDS_REMAINDER, None),
            id="one-paisa-over",
        ),
    ],
)
def test_a_refund_the_order_does_not_allow_is_refused(
    eligibility: Eligibility, request_: RefundRequest, expected: tuple[Refusal, str | None]
) -> None:
    with pytest.raises(RefundRefused) as refused:
        check_request(eligibility, request_)
    assert (refused.value.refusal, refused.value.detail) == expected
