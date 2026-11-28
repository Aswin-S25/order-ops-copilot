"""GET /orders/{id}: who may see which order (roadmap Phase 2 exit criteria)."""

import asyncio
import base64
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.auth import AuthContext
from app.main import create_app
from db.engine import create_engine
from db.models import Order, UserRole
from db.seed import seed_id
from db.session import create_session_factory, tenant_session
from services import orders
from tests.support import integration_settings, seed_test_database

pytestmark = [pytest.mark.integration, pytest.mark.security]

PASSWORD = "orders-test-password"
ALPHA_1001 = seed_id("alpha-market", "order", "ORD-1001")  # asha's
ALPHA_1004 = seed_id("alpha-market", "order", "ORD-1004")  # ravi's
BETA_1001 = seed_id("beta-bazaar", "order", "ORD-1001")
ASHA = ("alpha-market", "asha")
RAVI = ("alpha-market", "ravi")
MEERA = ("alpha-market", "meera")
SUMMARY_FIELDS = {
    "id",
    "order_number",
    "buyer_id",
    "seller_name",
    "status",
    "total",
    "placed_at",
    "delivered_at",
}


@pytest.fixture(scope="module", autouse=True)
def seeded_test_database() -> None:
    seed_test_database(PASSWORD)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(create_app(integration_settings())) as client:
        yield client


def login(client: TestClient, slug: str, handle: str) -> str:
    response = client.post(
        "/auth/login",
        json={"tenant_slug": slug, "email": f"{handle}@example.com", "password": PASSWORD},
    )
    return str(response.json()["access_token"])


def get(client: TestClient, path: str, as_user: tuple[str, str] | None, **params: Any) -> Any:
    headers = {}
    if as_user is not None:
        headers["Authorization"] = f"Bearer {login(client, *as_user)}"
    return client.get(path, headers=headers, params=params)


def get_order(client: TestClient, order_id: uuid.UUID, as_user: tuple[str, str] | None) -> Any:
    return get(client, f"/orders/{order_id}", as_user)


def every_page(client: TestClient, as_user: tuple[str, str], limit: int) -> list[list[Any]]:
    """Follow next_cursor to the end; each page is a list of orders."""
    pages, cursor = [], None
    while True:
        params = {"limit": limit} | ({"cursor": cursor} if cursor else {})
        body = get(client, "/orders", as_user, **params).json()
        pages.append(body["orders"])
        cursor = body["next_cursor"]
        if cursor is None:
            return pages


def test_a_buyer_reads_their_own_order(client: TestClient) -> None:
    response = get_order(client, ALPHA_1001, ("alpha-market", "asha"))
    order = response.json()
    # The exact contract: a field that goes missing fails here, and so does one added by accident.
    assert set(order) == {
        "id",
        "order_number",
        "buyer_id",
        "seller_name",
        "status",
        "total",
        "placed_at",
        "delivered_at",
        "items",
    }
    assert order["order_number"] == "ORD-1001"
    assert order["status"] == "delivered"
    assert order["delivered_at"] is not None
    assert order["order_number"] == "ORD-1001"
    assert order["buyer_id"] == str(seed_id("alpha-market", "user", "asha"))
    assert order["total"] == {"amount_minor": 2 * 1_299_00 + 899_00, "currency": "INR"}
    assert order["items"] == [
        {
            "sku": "DUP-014",
            "name": "Silk dupatta",
            "quantity": 1,
            "unit_price": {"amount_minor": 899_00, "currency": "INR"},
        },
        {
            "sku": "KUR-001",
            "name": "Cotton kurta",
            "quantity": 2,
            "unit_price": {"amount_minor": 1_299_00, "currency": "INR"},
        },
    ]


@pytest.mark.parametrize("order_id", [ALPHA_1001, ALPHA_1004], ids=["asha's", "ravi's"])
def test_support_reads_any_order_in_its_tenant(client: TestClient, order_id: uuid.UUID) -> None:
    assert get_order(client, order_id, ("alpha-market", "meera")).status_code == 200


@pytest.mark.parametrize(
    ("caller", "order_id"),
    [
        pytest.param(("alpha-market", "ravi"), ALPHA_1001, id="another-buyers-order"),
        pytest.param(("beta-bazaar", "asha"), ALPHA_1001, id="same-email-other-tenant"),
        pytest.param(("beta-bazaar", "meera"), ALPHA_1001, id="support-of-another-tenant"),
        pytest.param(("alpha-market", "asha"), uuid.uuid4(), id="no-such-order"),
    ],
)
def test_an_order_the_caller_may_not_see_does_not_exist(
    client: TestClient, caller: tuple[str, str], order_id: uuid.UUID
) -> None:
    response = get_order(client, order_id, caller)
    assert response.status_code == 404
    # Identical to "no such order": the caller cannot even learn that the id is real.
    assert {**response.json()["error"], "request_id": None} == {
        "code": "NOT_FOUND",
        "message": "Order not found.",
        "request_id": None,
    }


def test_an_order_needs_a_token(client: TestClient) -> None:
    assert get_order(client, ALPHA_1001, None).status_code == 401


def test_a_token_edited_to_claim_another_buyer_is_rejected(client: TestClient) -> None:
    # ravi keeps his real signature but rewrites the payload to say he is asha.
    header, payload, signature = login(client, "alpha-market", "ravi").split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims["sub"] = str(seed_id("alpha-market", "user", "asha"))
    edited = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()

    def read_asha_order(token: str) -> int:
        url = f"/orders/{ALPHA_1001}"
        return client.get(url, headers={"Authorization": f"Bearer {token}"}).status_code

    # His real token reaches the ownership check (404); the edited one is stopped before it
    # (401). Without the signature check, the edited one would read asha's order (200).
    assert read_asha_order(f"{header}.{payload}.{signature}") == 404
    assert read_asha_order(f"{header}.{edited}.{signature}") == 401


def test_the_service_filters_by_tenant_even_when_rls_would_not() -> None:
    # A session set to Beta (as if a bug passed the wrong tenant) and Alpha's support
    # user asking for Beta's order: RLS would show it, so only the service's own
    # tenant filter can hide it. The second lookup is the control: the row is there.
    alpha_support = AuthContext.for_user(
        seed_id("alpha-market", "user", "meera"), seed_id("alpha-market"), UserRole.SUPPORT
    )
    beta_support = AuthContext.for_user(
        seed_id("beta-bazaar", "user", "meera"), seed_id("beta-bazaar"), UserRole.SUPPORT
    )

    async def run() -> tuple[bool, bool]:
        engine = create_engine(integration_settings())
        try:
            sessions = create_session_factory(engine)
            async with tenant_session(sessions, seed_id("beta-bazaar")) as session:
                wrong = await orders.get_order(session, alpha_support, BETA_1001)
                right = await orders.get_order(session, beta_support, BETA_1001)
        finally:
            await engine.dispose()
        return wrong is None, right is not None

    assert asyncio.run(run()) == (True, True)


def test_a_buyer_lists_only_their_orders_newest_first(client: TestClient) -> None:
    response = get(client, "/orders", ASHA)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [o["order_number"] for o in body["orders"]] == [
        "ORD-1002",  # placed 3 days ago
        "ORD-1001",  # 6
        "ORD-1008",  # 8
        "ORD-1003",  # 12
    ]
    assert body["next_cursor"] is None
    # A list shows summaries: no items, and nothing else by accident.
    assert all(set(order) == SUMMARY_FIELDS for order in body["orders"])


def test_support_lists_the_whole_tenant(client: TestClient) -> None:
    orders = get(client, "/orders", MEERA).json()["orders"]
    assert {o["id"] for o in orders} == {
        str(seed_id("alpha-market", "order", f"ORD-{n}")) for n in range(1001, 1009)
    }


def test_pages_cover_every_order_exactly_once(client: TestClient) -> None:
    pages = every_page(client, MEERA, limit=3)
    assert [len(page) for page in pages] == [3, 3, 2]
    everything = get(client, "/orders", MEERA, limit=50).json()["orders"]
    assert [o["id"] for page in pages for o in page] == [o["id"] for o in everything]


def test_orders_placed_at_the_same_instant_are_paged_without_gaps(client: TestClient) -> None:
    # Ties are where keyset pagination breaks: without the id tiebreaker, a page boundary
    # inside a tie skips or repeats orders. Every Beta order gets the same placed_at.
    beta = seed_id("beta-bazaar")

    async def tie_every_beta_order() -> None:
        engine = create_engine(integration_settings())
        try:
            async with tenant_session(create_session_factory(engine), beta) as session:
                await session.execute(
                    update(Order).values(placed_at=datetime(2026, 1, 1, tzinfo=UTC))
                )
        finally:
            await engine.dispose()

    asyncio.run(tie_every_beta_order())
    pages = every_page(client, ("beta-bazaar", "meera"), limit=3)
    ids = [o["id"] for page in pages for o in page]
    assert len(ids) == len(set(ids)) == 8
    assert ids == sorted(ids, reverse=True)  # the tiebreaker: id, descending


def test_a_cursor_cannot_reach_orders_the_caller_may_not_see(client: TestClient) -> None:
    # A cursor is only a position. Support's cursor, replayed by a buyer, still shows that
    # buyer nothing but their own orders.
    support_cursor = get(client, "/orders", MEERA, limit=1).json()["next_cursor"]
    orders = get(client, "/orders", RAVI, cursor=support_cursor).json()["orders"]
    assert orders
    assert {o["buyer_id"] for o in orders} == {str(seed_id("alpha-market", "user", "ravi"))}


def test_a_buyer_reads_their_shipment_newest_event_first(client: TestClient) -> None:
    response = get(client, f"/orders/{ALPHA_1001}/shipments", ASHA)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["order_id"] == str(ALPHA_1001)
    [shipment] = body["shipments"]
    assert set(shipment) == {
        "carrier",
        "tracking_number",
        "status",
        "eta",
        "last_event_at",
        "events",
    }
    assert (shipment["carrier"], shipment["status"]) == ("mock-express", "delivered")
    assert [e["status"] for e in shipment["events"]] == [
        "DELIVERED",
        "OUT_FOR_DELIVERY",
        "PICKED_UP",
    ]
    assert set(shipment["events"][0]) == {"occurred_at", "status", "location", "description"}


def test_an_order_not_yet_shipped_has_no_shipments(client: TestClient) -> None:
    # Visible but unshipped is an empty list, a different answer from "no such order".
    response = get(client, f"/orders/{ALPHA_1004}/shipments", RAVI)
    assert response.status_code == 200
    assert response.json() == {"order_id": str(ALPHA_1004), "shipments": []}


@pytest.mark.parametrize(
    ("caller", "order_id"),
    [
        pytest.param(RAVI, ALPHA_1001, id="another-buyers-order"),
        pytest.param(("beta-bazaar", "asha"), ALPHA_1001, id="same-email-other-tenant"),
        pytest.param(ASHA, uuid.uuid4(), id="no-such-order"),
    ],
)
def test_shipments_of_an_order_the_caller_may_not_see_do_not_exist(
    client: TestClient, caller: tuple[str, str], order_id: uuid.UUID
) -> None:
    response = get(client, f"/orders/{order_id}/shipments", caller)
    assert response.status_code == 404
    assert response.json()["error"]["message"] == "Order not found."
