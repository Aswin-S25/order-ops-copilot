"""The tool catalog as the model will see it, without a database."""

import types
import typing
import uuid
from typing import Any

import pytest
from pydantic import BaseModel

from app.auth import AuthContext, Scope
from db.models import UserRole
from services.refunds import RefundRequest
from tests.support import assert_strict_schema
from tools.catalog import REGISTRY
from tools.common import Amount
from tools.registry import IDENTITY_FIELDS, SideEffect, field_names

TOOLS = list(REGISTRY.specs.values())
NAMES = [spec.name for spec in TOOLS]


def test_the_seven_tools() -> None:
    assert NAMES == [
        "get_order",
        "list_recent_orders",
        "get_shipments",
        "get_refund_eligibility",
        "search_policies",
        "create_refund",
        "send_email",
    ]


@pytest.mark.parametrize("spec", TOOLS, ids=NAMES)
def test_every_tool_schema_passes_the_strict_mode_rules(spec: Any) -> None:
    assert_strict_schema(spec.openai_tool()["parameters"])
    assert spec.openai_tool()["strict"] is True


@pytest.mark.security
@pytest.mark.parametrize("spec", TOOLS, ids=NAMES)
def test_no_tool_argument_carries_identity(spec: Any) -> None:
    # ADR-0005 over the real schemas, at every depth. ToolSpec already refuses such a field
    # when it is built; this test says so about the seven tools by name.
    names = field_names(spec.parameters)
    assert not names & IDENTITY_FIELDS
    assert not {name for name in names if name.endswith("user_id") or name == "requested_by"}


def test_only_the_two_writes_change_anything_and_only_a_refund_needs_approval() -> None:
    effects = {spec.name: (spec.side_effect, spec.requires_approval) for spec in TOOLS}
    assert {name for name, (effect, _) in effects.items() if effect is SideEffect.WRITE} == {
        "create_refund",
        "send_email",
    }
    assert [name for name, (_, approval) in effects.items() if approval] == ["create_refund"]


def test_create_refund_takes_exactly_what_the_approval_hash_covers() -> None:
    # The approval binds sha256 of RefundRequest's fields (Step 3.3). Different arguments
    # here would mean the model proposes one thing and the hash covers another.
    assert REGISTRY.specs["create_refund"].args is RefundRequest


def test_the_scope_each_tool_needs() -> None:
    assert {spec.name: spec.scopes for spec in TOOLS} == {
        "get_order": {Scope.ORDERS_READ},
        "list_recent_orders": {Scope.ORDERS_READ},
        "get_shipments": {Scope.SHIPMENTS_READ},
        "get_refund_eligibility": {Scope.REFUNDS_ELIGIBILITY},
        "search_policies": {Scope.POLICIES_READ},
        "create_refund": {Scope.REFUNDS_REQUEST},
        "send_email": {Scope.EMAIL_SEND},
    }


@pytest.mark.security
def test_a_principal_without_a_scope_is_not_offered_that_tool() -> None:
    buyer = AuthContext.for_user(uuid.uuid4(), uuid.uuid4(), UserRole.BUYER)
    reader = AuthContext(
        buyer.user_id, buyer.tenant_id, UserRole.BUYER, buyer.scopes - {Scope.REFUNDS_REQUEST}
    )
    assert [spec.name for spec in REGISTRY.exposed_to(buyer)] == NAMES
    assert "create_refund" not in [spec.name for spec in REGISTRY.exposed_to(reader)]


@pytest.mark.parametrize(
    ("minor", "display"),
    [
        (1_299_00, "INR 1,299.00"),
        (5, "INR 0.05"),
        (50, "INR 0.50"),
        (1_00_000_00, "INR 100,000.00"),
    ],
)
def test_amounts_carry_minor_units_and_a_figure_to_read_out(minor: int, display: str) -> None:
    assert Amount.of(minor, "INR") == Amount(amount_minor=minor, currency="INR", display=display)


# What a tool must never hand the model: whose data it is (identity comes from the context,
# ADR-0005), credentials, and text a buyer wrote (an injection fixture lives there).
NEVER_RETURNED = IDENTITY_FIELDS | {
    "buyer_note",
    "password_hash",
    "requested_by",
    "decided_by",
    "idempotency_key",
}


def result_fields(annotation: Any) -> set[str]:
    """Every field name of a result model, through nested models, lists and optionals."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        names = set(annotation.model_fields)
        for field in annotation.model_fields.values():
            names |= result_fields(field.annotation)
        return names
    if isinstance(annotation, types.UnionType) or typing.get_origin(annotation) is not None:
        return set().union(*(result_fields(arg) for arg in typing.get_args(annotation)))
    return set()


@pytest.mark.security
@pytest.mark.parametrize("spec", TOOLS, ids=NAMES)
def test_no_result_carries_identity_credentials_or_buyer_text(spec: Any) -> None:
    returned = typing.get_type_hints(spec.fn)["return"]
    names = result_fields(returned)
    assert "order_id" in names or "passages" in names or "email_id" in names  # not vacuous
    assert not names & NEVER_RETURNED
