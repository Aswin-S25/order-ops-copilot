"""GET /orders/{id}/refund-eligibility against the seeded orders and real refund rows."""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from db.models import RefundStatus
from db.seed import seed_id
from tests.support import add_refund, integration_settings, seed_test_database

pytestmark = pytest.mark.integration

PASSWORD = "eligibility-test-password"
AFTER_DELIVERY = ["damaged", "wrong_item", "other"]


@pytest.fixture(scope="module", autouse=True)
def seeded_test_database() -> None:
    seed_test_database(PASSWORD)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(create_app(integration_settings())) as client:
        yield client


def eligibility(client: TestClient, slug: str, handle: str, order_id: uuid.UUID) -> Any:
    token = client.post(
        "/auth/login",
        json={"tenant_slug": slug, "email": f"{handle}@example.com", "password": PASSWORD},
    ).json()["access_token"]
    return client.get(
        f"/orders/{order_id}/refund-eligibility", headers={"Authorization": f"Bearer {token}"}
    )


# Every seeded order, as its own buyer: one scenario per order (db/seed.py).
@pytest.mark.parametrize(
    ("buyer", "order_number", "reason", "refund_reasons", "total_minor"),
    [
        ("asha", "ORD-1001", None, AFTER_DELIVERY, 3_497_00),
        ("asha", "ORD-1002", "IN_TRANSIT", [], 1_047_00),
        ("asha", "ORD-1003", None, ["not_delivered"], 2_450_00),
        ("ravi", "ORD-1004", "NOT_SHIPPED", [], 996_00),
        ("ravi", "ORD-1005", "CANCELLED", [], 399_00),
        ("ravi", "ORD-1006", "OUTSIDE_RETURN_WINDOW", [], 1_799_00),
        ("ravi", "ORD-1007", None, ["not_delivered"], 3_499_00),
        ("asha", "ORD-1008", None, AFTER_DELIVERY, 1_150_00),
    ],
)
def test_each_seeded_order(
    client: TestClient,
    buyer: str,
    order_number: str,
    reason: str | None,
    refund_reasons: list[str],
    total_minor: int,
) -> None:
    order_id = seed_id("alpha-market", "order", order_number)
    response = eligibility(client, "alpha-market", buyer, order_id)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "order_id": str(order_id),
        "eligible": reason is None,
        "reason": reason,
        "refund_reasons": refund_reasons,
        "refundable_remainder": {"amount_minor": total_minor, "currency": "INR"},
    }


def test_refunds_reduce_the_remainder_of_their_own_order_only(client: TestClient) -> None:
    # Beta's copies of the seed, so the Alpha table above keeps its untouched totals.
    beta_1001 = seed_id("beta-bazaar", "order", "ORD-1001")
    beta_1008 = seed_id("beta-bazaar", "order", "ORD-1008")
    add_refund("beta-bazaar", "ORD-1001", 1_000_00, RefundStatus.SUCCEEDED)
    add_refund("beta-bazaar", "ORD-1001", 500_00, RefundStatus.PROCESSING)
    add_refund("beta-bazaar", "ORD-1001", 3_497_00, RefundStatus.FAILED)
    partly = eligibility(client, "beta-bazaar", "asha", beta_1001).json()
    other_order = eligibility(client, "beta-bazaar", "asha", beta_1008).json()
    add_refund("beta-bazaar", "ORD-1001", 1_997_00, RefundStatus.SUCCEEDED)
    fully = eligibility(client, "beta-bazaar", "asha", beta_1001).json()

    assert (partly["eligible"], partly["refundable_remainder"]["amount_minor"]) == (True, 1_997_00)
    assert other_order["refundable_remainder"]["amount_minor"] == 1_150_00
    assert (fully["eligible"], fully["reason"], fully["refundable_remainder"]["amount_minor"]) == (
        False,
        "FULLY_REFUNDED",
        0,
    )


@pytest.mark.security
@pytest.mark.parametrize(
    ("slug", "handle", "order_id"),
    [
        pytest.param(
            "alpha-market",
            "ravi",
            seed_id("alpha-market", "order", "ORD-1001"),
            id="another-buyers-order",
        ),
        pytest.param(
            "beta-bazaar", "asha", seed_id("alpha-market", "order", "ORD-1001"), id="other-tenant"
        ),
        pytest.param("alpha-market", "asha", uuid.uuid4(), id="no-such-order"),
    ],
)
def test_eligibility_of_an_order_the_caller_may_not_see_does_not_exist(
    client: TestClient, slug: str, handle: str, order_id: uuid.UUID
) -> None:
    response = eligibility(client, slug, handle, order_id)
    assert response.status_code == 404
    assert response.json()["error"]["message"] == "Order not found."
