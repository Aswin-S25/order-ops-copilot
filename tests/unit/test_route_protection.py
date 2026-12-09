"""Every route needs a token unless it is on the public list: new routes start protected."""

import dataclasses
import re
import uuid
from collections.abc import Iterator
from datetime import timedelta

import pytest
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient

from app.auth import AuthContext, Scope, issue_access_token
from app.main import create_app
from db.models import UserRole
from tests.support import make_settings

pytestmark = pytest.mark.security

# The only routes anyone may call without a token. A route added later fails this file
# until it either requires a token or is deliberately added here.
PUBLIC = {
    ("GET", "/health/live"),
    ("GET", "/health/ready"),
    ("POST", "/auth/login"),
    ("GET", "/openapi.json"),
    ("GET", "/docs"),
    ("GET", "/docs/oauth2-redirect"),
    ("GET", "/redoc"),
    # The demo page and its two files: they hold no data (ADR-0013).
    ("GET", "/"),
    ("GET", "/app.js"),
    ("GET", "/app.css"),
}

SETTINGS = make_settings()
APP = create_app(SETTINGS)


def every_route() -> set[tuple[str, str]]:
    # The walk FastAPI's own OpenAPI generator uses, so it sees into included routers,
    # but it also yields the routes hidden from the schema.
    routes = set()
    for route in iter_route_contexts(APP.routes):
        assert route.methods is not None, f"not an HTTP route, decide how to protect it: {route}"
        routes |= {(method, route.path) for method in route.methods - {"HEAD"}}
    return routes


ROUTES = every_route()
PROTECTED = sorted(ROUTES - PUBLIC)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(APP) as client:
        yield client


def test_the_route_lists_are_real() -> None:
    # A stale public entry would let a future route at that path skip this check, and a
    # walk that missed the included routers would leave nothing to check.
    assert PUBLIC <= ROUTES
    assert {("GET", "/auth/me"), ("GET", "/orders/{order_id}")} <= set(PROTECTED)


@pytest.mark.parametrize(("method", "path"), PROTECTED, ids=[f"{m} {p}" for m, p in PROTECTED])
def test_every_other_route_needs_a_token(client: TestClient, method: str, path: str) -> None:
    url = re.sub(r"\{[^}]+\}", str(uuid.UUID(int=0)), path)
    response = client.request(method, url)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


# The scope each protected route needs. A route added later fails here until it is listed,
# so no route can be protected by a token alone by accident.
ROUTE_SCOPES = {
    ("GET", "/orders"): Scope.ORDERS_READ,
    ("GET", "/orders/{order_id}"): Scope.ORDERS_READ,
    ("GET", "/orders/{order_id}/shipments"): Scope.SHIPMENTS_READ,
    ("GET", "/orders/{order_id}/refund-eligibility"): Scope.REFUNDS_ELIGIBILITY,
    ("POST", "/admin/policies"): Scope.POLICIES_MANAGE,
    ("POST", "/conversations"): Scope.CONVERSATIONS,
    ("GET", "/conversations/{conversation_id}/messages"): Scope.CONVERSATIONS,
    ("POST", "/conversations/{conversation_id}/messages"): Scope.CONVERSATIONS,
    ("GET", "/runs/{run_id}"): Scope.CONVERSATIONS,
    ("GET", "/runs/{run_id}/events"): Scope.CONVERSATIONS,
}
TOKEN_ONLY = {("GET", "/auth/me")}  # who you are: any valid token may ask
SCOPED = sorted(ROUTE_SCOPES.items())
SUPPORT = AuthContext.for_user(uuid.UUID(int=1), uuid.UUID(int=2), UserRole.SUPPORT)


def bearer(context: AuthContext) -> dict[str, str]:
    token = issue_access_token(context, secret=SETTINGS.jwt_secret, ttl=timedelta(minutes=5))
    return {"Authorization": f"Bearer {token}"}


def test_every_protected_route_is_listed_with_the_scope_it_needs() -> None:
    assert set(ROUTE_SCOPES) | TOKEN_ONLY == set(PROTECTED)
    assert not set(ROUTE_SCOPES) & TOKEN_ONLY


@pytest.mark.parametrize(("route", "scope"), SCOPED, ids=[f"{m} {p}" for (m, p), _ in SCOPED])
def test_a_token_lacking_only_the_routes_scope_is_refused(
    client: TestClient, route: tuple[str, str], scope: Scope
) -> None:
    # Support holds every scope, so the one removed here is the only thing missing: a 403
    # means the route checks exactly this scope (the 2.5 test only shows it needs a token).
    assert SUPPORT.scopes == set(Scope)
    method, path = route
    without = dataclasses.replace(SUPPORT, scopes=SUPPORT.scopes - {scope})
    url = re.sub(r"\{[^}]+\}", str(uuid.UUID(int=0)), path)
    response = client.request(method, url, headers=bearer(without))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


def test_a_token_only_route_needs_no_scope(client: TestClient) -> None:
    nobody = dataclasses.replace(SUPPORT, scopes=frozenset())
    response = client.get("/auth/me", headers=bearer(nobody))
    assert (response.status_code, response.json()["scopes"]) == (200, [])
