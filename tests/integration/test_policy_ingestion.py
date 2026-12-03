"""Policy ingestion against real rows, and POST /admin/policies."""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.llm_gateway import LLMError
from app.dependencies import get_embedder
from app.main import create_app
from db.engine import create_engine
from db.seed import seed_id
from db.session import create_session_factory, tenant_session
from services.policies import IngestedPolicy, PolicyDocumentIn, ingest_policy, load_corpus
from tests.support import FakeEmbedder, integration_settings, query_as_tenant, seed_test_database

pytestmark = pytest.mark.integration

ALPHA, BETA = seed_id("alpha-market"), seed_id("beta-bazaar")
PASSWORD = "policy-ingestion-test-password"
CORPUS = Path(__file__).resolve().parents[2] / "db" / "policies"
HOLD = 0.3  # seconds two uploads are given to get past a lock that is missing
BODY = {
    "slug": "gift-wrapping",
    "title": "Gift wrapping",
    "effective_from": "2026-01-01T00:00:00+05:30",
    "content": "# Charges\n\nGift wrapping costs 49 INR per item.",
}
DOCUMENT = PolicyDocumentIn.model_validate(BODY)


@pytest.fixture(autouse=True)
def seeded_test_database() -> None:
    # Fresh for every test: versions and chunks from one test must not count in the next.
    seed_test_database(PASSWORD)


def run[T](body: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]]) -> T:
    async def main() -> T:
        engine = create_engine(integration_settings())
        try:
            return await body(create_session_factory(engine))
        finally:
            await engine.dispose()

    return asyncio.run(main())


def ingest(
    document: PolicyDocumentIn, embedder: FakeEmbedder, tenant: Any = ALPHA
) -> IngestedPolicy:
    return run(lambda sessions: ingest_policy(sessions, tenant, document, embedder))


def scalar(tenant: Any, sql: str, **params: Any) -> Any:
    [(value,)] = query_as_tenant(tenant, sql, **params)
    return value


def test_the_corpus_is_stored_with_versions_vectors_and_search_terms() -> None:
    embedder = FakeEmbedder()
    results = [ingest(document, embedder) for document in load_corpus(CORPUS)]

    assert all(result.created for result in results)
    versions = [(r.slug, r.version) for r in results if r.slug == "returns-and-refunds"]
    assert versions == [("returns-and-refunds", 1), ("returns-and-refunds", 2)]
    assert scalar(ALPHA, "SELECT count(*) FROM policy_documents") == 10
    assert scalar(ALPHA, "SELECT count(*) FROM policy_chunks") == sum(r.chunks for r in results)
    assert scalar(ALPHA, "SELECT DISTINCT vector_dims(embedding) FROM policy_chunks") == 1536
    # The generated tsvector is filled in by Postgres: keyword search works straight away.
    matches = query_as_tenant(
        ALPHA,
        "SELECT d.slug FROM policy_chunks c JOIN policy_documents d ON d.id = c.document_id"
        " WHERE c.tsv @@ plainto_tsquery('english', 'one-time code')",
    )
    assert [row.slug for row in matches] == ["account-and-contact"]


def test_uploading_the_same_document_again_changes_nothing_and_costs_nothing() -> None:
    embedder = FakeEmbedder()
    first = ingest(DOCUMENT, embedder)
    again = ingest(DOCUMENT, embedder)

    assert (again.document_id, again.version, again.created) == (first.document_id, 1, False)
    assert len(embedder.calls) == 1  # the repeat never reached the embedding model
    assert scalar(ALPHA, "SELECT count(*) FROM policy_documents") == 1


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"content": "# Charges\n\nGift wrapping is free."}, id="content"),
        pytest.param({"title": "Gift wrap"}, id="title"),
        pytest.param({"effective_from": "2026-02-01T00:00:00+05:30"}, id="effective-date"),
    ],
)
def test_a_changed_document_becomes_the_next_version_and_the_old_one_stays(
    change: dict[str, Any],
) -> None:
    embedder = FakeEmbedder()
    first = ingest(DOCUMENT, embedder)
    # Validated again (model_copy would skip validation and keep the date a string).
    second = ingest(PolicyDocumentIn.model_validate({**BODY, **change}), embedder)

    assert (second.version, second.created) == (2, True)
    rows = query_as_tenant(ALPHA, "SELECT id, version FROM policy_documents ORDER BY version")
    assert [(row.id, row.version) for row in rows] == [
        (first.document_id, 1),
        (second.document_id, 2),
    ]


def test_uploading_an_older_version_again_adds_nothing() -> None:
    # The dev loader sends v1 and then v2 on every run: v1 must not come back as v3.
    embedder = FakeEmbedder()
    first = ingest(DOCUMENT, embedder)
    ingest(PolicyDocumentIn.model_validate({**BODY, "title": "Gift wrap"}), embedder)
    again = ingest(DOCUMENT, embedder)

    assert (again.document_id, again.version, again.created) == (first.document_id, 1, False)
    assert len(embedder.calls) == 2
    assert scalar(ALPHA, "SELECT count(*) FROM policy_documents") == 2


def test_an_embedding_failure_writes_nothing() -> None:
    with pytest.raises(LLMError):
        ingest(DOCUMENT, FakeEmbedder(failing=True))
    assert scalar(ALPHA, "SELECT count(*) FROM policy_documents") == 0


@pytest.mark.security
def test_a_tenants_policies_are_invisible_to_another_tenant() -> None:
    ingest(DOCUMENT, FakeEmbedder())
    assert scalar(BETA, "SELECT count(*) FROM policy_documents") == 0
    assert scalar(BETA, "SELECT count(*) FROM policy_chunks") == 0
    # The same slug is free in the other tenant, starting again at version 1.
    assert ingest(DOCUMENT, FakeEmbedder(), BETA).version == 1


def test_concurrent_uploads_of_a_new_policy_make_one_version() -> None:
    embedder = FakeEmbedder()

    async def body(sessions: async_sessionmaker[AsyncSession]) -> tuple[bool, list[Any]]:
        # Hold the slug's lock, as an upload in progress would, while two more start.
        async with tenant_session(sessions, ALPHA) as session:
            key = f"policy:{ALPHA}:{DOCUMENT.slug}"
            await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
            both = [
                asyncio.create_task(ingest_policy(sessions, ALPHA, DOCUMENT, embedder))
                for _ in range(2)
            ]
            await asyncio.sleep(HOLD)
            blocked = not any(task.done() for task in both)
        return blocked, await asyncio.gather(*both, return_exceptions=True)

    blocked, results = run(body)

    assert blocked  # both made their embeddings, then waited for the slug's lock
    assert sorted((r.version, r.created) for r in results) == [(1, False), (1, True)]
    assert scalar(ALPHA, "SELECT count(*) FROM policy_documents") == 1


@pytest.fixture
def api() -> Iterator[tuple[TestClient, FakeEmbedder]]:
    embedder = FakeEmbedder()
    app = create_app(integration_settings())
    app.dependency_overrides[get_embedder] = lambda: embedder
    with TestClient(app) as client:
        yield client, embedder


def upload(client: TestClient, handle: str, body: dict[str, Any]) -> Any:
    token = client.post(
        "/auth/login",
        json={
            "tenant_slug": "alpha-market",
            "email": f"{handle}@example.com",
            "password": PASSWORD,
        },
    ).json()["access_token"]
    return client.post("/admin/policies", json=body, headers={"Authorization": f"Bearer {token}"})


def test_support_uploads_a_policy_and_a_repeat_is_a_200(
    api: tuple[TestClient, FakeEmbedder],
) -> None:
    client, _ = api
    created = upload(client, "meera", BODY)
    repeated = upload(client, "meera", BODY)

    assert created.status_code == 201
    assert created.json() == {
        "document_id": created.json()["document_id"],
        "slug": "gift-wrapping",
        "version": 1,
        "chunks": 1,
        "created": True,
    }
    assert repeated.status_code == 200
    assert repeated.json() == {**created.json(), "chunks": 0, "created": False}


@pytest.mark.security
def test_a_buyer_cannot_upload_policies(api: tuple[TestClient, FakeEmbedder]) -> None:
    client, embedder = api
    response = upload(client, "asha", BODY)

    assert response.status_code == 403
    assert embedder.calls == []
    assert scalar(ALPHA, "SELECT count(*) FROM policy_documents") == 0


def test_an_embedding_outage_is_a_503_that_names_no_provider(
    api: tuple[TestClient, FakeEmbedder],
) -> None:
    client, embedder = api
    embedder.failing = True
    response = upload(client, "meera", BODY)

    assert response.status_code == 503
    assert {**response.json()["error"], "request_id": None} == {
        "code": "UPSTREAM_UNAVAILABLE",
        "message": "Embeddings are unavailable; try again later.",
        "request_id": None,
    }


def test_a_malformed_upload_is_a_422(api: tuple[TestClient, FakeEmbedder]) -> None:
    client, embedder = api
    response = upload(client, "meera", {**BODY, "effective_from": "2026-01-01"})
    assert response.status_code == 422
    assert embedder.calls == []
