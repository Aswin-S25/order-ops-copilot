"""Cross-tenant jobs (OD-2): the SECURITY DEFINER functions, the reconciler, the dispatcher."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import AuthContext
from app.redis_client import create_redis
from db.engine import create_engine
from db.models import UserRole
from db.seed import seed_id
from db.session import create_session_factory, tenant_session
from services import conversations
from services.carrier import CarrierClient
from services.email import EmailRequest, enqueue_email
from services.runs import RUNS_STREAM
from tests.support import (
    FakeEmbedder,
    MockMailer,
    ScriptedModel,
    integration_settings,
    message_item,
    response_body,
    seed_test_database,
)
from worker.jobs import dispatch_emails, reconcile, touch_if_stale
from worker.worker import Timing, Worker

pytestmark = [pytest.mark.integration, pytest.mark.security]

ALPHA, BETA = seed_id("alpha-market"), seed_id("beta-bazaar")
SETTINGS = integration_settings()
STALE = timedelta(seconds=30)
AGES_AGO = timedelta(minutes=1)


def asha(tenant_id: uuid.UUID) -> AuthContext:
    slug = "alpha-market" if tenant_id == ALPHA else "beta-bazaar"
    return AuthContext.for_user(seed_id(slug, "user", "asha"), tenant_id, UserRole.BUYER)


@pytest.fixture(autouse=True)
def seeded_test_database() -> None:
    seed_test_database("cross-tenant-jobs-test-password")


@dataclass
class World:
    sessions: async_sessionmaker[AsyncSession]
    redis: Any

    async def rows(self, tenant_id: uuid.UUID | None, statement: str, **params: Any) -> list[Any]:
        """As the runtime role: in one tenant, or with no tenant at all."""
        if tenant_id is None:
            async with self.sessions() as session, session.begin():
                result = await session.execute(text(statement), params)
                return list(result.all()) if result.returns_rows else []
        async with tenant_session(self.sessions, tenant_id) as session:
            result = await session.execute(text(statement), params)
            return list(result.all()) if result.returns_rows else []

    async def run(
        self,
        tenant_id: uuid.UUID,
        status: str = "queued",
        *,
        age: timedelta = AGES_AGO,
        lease_expired: timedelta | None = None,
    ) -> uuid.UUID:
        """A run posted the API's way, its job never queued, last touched `age` ago."""
        async with tenant_session(self.sessions, tenant_id) as session:
            conversation = await conversations.create_conversation(session, asha(tenant_id))
        async with tenant_session(self.sessions, tenant_id) as session:
            posted = await conversations.post_message(
                session,
                asha(tenant_id),
                conversation.id,
                "Where is ORD-1001?",
                key=None,
                model="test-model",
                now=datetime.now(UTC),
            )
        assert posted is not None
        await self.rows(
            tenant_id,
            "UPDATE agent_runs SET status = CAST(:status AS varchar),"
            " updated_at = now() - CAST(:age AS interval),"
            " stop_reason = CASE WHEN CAST(:status AS varchar) = 'completed'"
            " THEN 'final_answer' END,"
            " lease_owner = CASE WHEN CAST(:expired AS interval) IS NOT NULL THEN 'gone' END,"
            " lease_expires_at = now() - CAST(:expired AS interval) WHERE id = :id",
            status=status,
            age=age,
            expired=lease_expired,
            id=posted.run_id,
        )
        return posted.run_id

    async def jobs(self) -> list[tuple[str, str]]:
        entries = await self.redis.xrange(RUNS_STREAM)
        return [(f[b"tenant_id"].decode(), f[b"run_id"].decode()) for _, f in entries]


@asynccontextmanager
async def world() -> AsyncIterator[World]:
    engine = create_engine(SETTINGS)
    redis = create_redis(SETTINGS)
    await redis.delete(RUNS_STREAM)
    try:
        yield World(create_session_factory(engine), redis)
    finally:
        await redis.delete(RUNS_STREAM)
        await redis.aclose()
        await engine.dispose()


def play(scenario: Callable[[World], Awaitable[None]]) -> None:
    async def main() -> None:
        async with world() as w:
            await scenario(w)

    asyncio.run(main())


FUNCTIONS = ("runs_to_requeue", "emails_due")


def test_the_functions_run_as_their_owner_with_nothing_to_hijack() -> None:
    async def scenario(w: World) -> None:
        rows = await w.rows(
            None,
            "SELECT p.proname, p.prosecdef, p.proowner::regrole::text AS owner,"
            " p.proconfig, pg_get_function_result(p.oid) AS result"
            " FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace"
            " AND p.proname = ANY(:names)",
            names=list(FUNCTIONS),
        )
        assert sorted(row.proname for row in rows) == sorted(FUNCTIONS)
        for row in rows:
            assert (row.prosecdef, row.owner) == (True, "app_owner")
            assert row.proconfig == ['search_path=""']  # no caller-supplied objects
            assert row.result == "TABLE(id uuid, tenant_id uuid)"  # nothing else leaves

    play(scenario)


def test_only_the_runtime_role_may_call_them() -> None:
    async def scenario(w: World) -> None:
        rows = await w.rows(
            None,
            "SELECT p.proname, coalesce(r.rolname, 'PUBLIC') AS grantee"
            " FROM pg_proc p, aclexplode(p.proacl) a LEFT JOIN pg_roles r ON r.oid = a.grantee"
            " WHERE p.pronamespace = 'public'::regnamespace AND p.proname = ANY(:names)"
            " AND a.privilege_type = 'EXECUTE'",
            names=list(FUNCTIONS),
        )
        for name in FUNCTIONS:
            assert {row.grantee for row in rows if row.proname == name} == {
                "app_owner",
                "app_user",
            }

    play(scenario)


def test_the_owners_policy_does_not_reach_the_runtime_role() -> None:
    async def scenario(w: World) -> None:
        await w.run(ALPHA)
        await w.run(BETA)
        policies = await w.rows(
            None,
            "SELECT tablename, roles::text, cmd FROM pg_policies"
            " WHERE policyname = 'cross_tenant_jobs' ORDER BY tablename",
        )
        assert [tuple(row) for row in policies] == [
            ("agent_runs", "{app_owner}", "SELECT"),
            ("email_outbox", "{app_owner}", "SELECT"),
        ]
        # The runtime role still sees no run without a tenant, and only its tenant's with one.
        [(unscoped,)] = await w.rows(None, "SELECT count(*) FROM agent_runs")
        [(alpha,)] = await w.rows(ALPHA, "SELECT count(*) FROM agent_runs")
        assert (unscoped, alpha) == (0, 1)

    play(scenario)


def test_runs_to_requeue_finds_runs_that_lost_their_job_in_every_tenant() -> None:
    async def scenario(w: World) -> None:
        lost = {
            await w.run(ALPHA): ALPHA,  # queued a minute ago
            await w.run(BETA): BETA,
            await w.run(ALPHA, "running", lease_expired=AGES_AGO): ALPHA,  # its worker died
        }
        await w.run(ALPHA, age=timedelta(seconds=1))  # just queued
        await w.run(ALPHA, "running", lease_expired=timedelta(seconds=5))  # XAUTOCLAIM's turn
        await w.run(ALPHA, "running", lease_expired=-timedelta(minutes=5))  # alive
        await w.run(ALPHA, "running")  # no lease at all (a run from before Step 4.5)
        await w.run(ALPHA, "completed")

        rows = await w.rows(None, "SELECT * FROM runs_to_requeue(:stale, 100)", stale=STALE)
        assert {row.id: row.tenant_id for row in rows} == lost
        assert list(rows[0]._fields) == ["id", "tenant_id"]
        assert len(await w.rows(None, "SELECT * FROM runs_to_requeue(:stale, 2)", stale=STALE)) == 2

    play(scenario)


def test_emails_due_finds_due_emails_in_every_tenant() -> None:
    async def scenario(w: World) -> None:
        now = datetime.now(UTC)

        async def email(tenant_id: uuid.UUID, call_id: str, due: datetime) -> uuid.UUID:
            run_id = await w.run(tenant_id, "running")
            request = EmailRequest(to="asha@example.com", subject="Order", body="Shipped.")
            async with tenant_session(w.sessions, tenant_id) as session:
                queued = await enqueue_email(
                    session, asha(tenant_id), run_id, call_id, request, now=due
                )
            return queued.email_id

        due = {
            (await email(ALPHA, "c1", now - timedelta(minutes=1)), ALPHA),
            (await email(BETA, "c1", now - timedelta(seconds=1)), BETA),
        }
        later = await email(ALPHA, "c2", now + timedelta(hours=1))
        sent = await email(BETA, "c2", now - timedelta(minutes=1))
        await w.rows(
            BETA, "UPDATE email_outbox SET status = 'sent', sent_at = now() WHERE id = :id", id=sent
        )

        rows = await w.rows(None, "SELECT * FROM emails_due(100)")
        assert {(row.id, row.tenant_id) for row in rows} == due
        assert later not in {row.id for row in rows}
        assert len(await w.rows(None, "SELECT * FROM emails_due(1)")) == 1

    play(scenario)


def test_a_run_whose_job_was_lost_is_queued_again_once() -> None:
    async def scenario(w: World) -> None:
        alpha, beta = await w.run(ALPHA), await w.run(BETA)

        # Two workers' reconcilers at the same moment: each run is queued once.
        counts = await asyncio.gather(
            reconcile(w.sessions, w.redis), reconcile(w.sessions, w.redis)
        )
        assert sum(counts) == 2
        assert sorted(await w.jobs()) == sorted([(str(ALPHA), str(alpha)), (str(BETA), str(beta))])
        [(touched,)] = await w.rows(
            ALPHA,
            "SELECT now() - updated_at < interval '5 seconds' FROM agent_runs WHERE id = :id",
            id=alpha,
        )
        assert touched  # queued again just now: not again for another 30 seconds
        assert await reconcile(w.sessions, w.redis) == 0

    play(scenario)


def test_a_run_that_moved_on_meanwhile_is_not_queued_again() -> None:
    async def scenario(w: World) -> None:
        ended = await w.run(ALPHA, "completed")
        claimed = await w.run(ALPHA, "running", lease_expired=-timedelta(minutes=5))
        for run_id in (ended, claimed):
            assert not await touch_if_stale(w.sessions, ALPHA, run_id, STALE)

    play(scenario)


def test_a_requeued_run_is_run_by_a_worker() -> None:
    async def scenario(w: World) -> None:
        run_id = await w.run(BETA)  # its XADD failed when it was posted
        assert await reconcile(w.sessions, w.redis) == 1
        model = ScriptedModel(response_body(message_item("It was delivered.")))
        async with httpx.AsyncClient() as http:  # a final answer needs no tools
            worker = Worker(
                name="w1",
                redis=w.redis,
                sessions=w.sessions,
                model_for=lambda _: model,
                embedder=FakeEmbedder(),
                carrier=CarrierClient(http),
                timing=Timing(block_ms=100),
            )
            await worker.setup()
            assert await worker.poll() == 1
        [(status,)] = await w.rows(BETA, "SELECT status FROM agent_runs WHERE id = :id", id=run_id)
        assert status == "completed"

    play(scenario)


def test_due_emails_of_every_tenant_are_delivered_once() -> None:
    async def scenario(w: World) -> None:
        now = datetime.now(UTC)
        for tenant_id in (ALPHA, BETA):
            for call_id in ("c1", "c2"):
                run_id = await w.run(tenant_id, "running")
                request = EmailRequest(to="asha@example.com", subject="Order", body="Shipped.")
                async with tenant_session(w.sessions, tenant_id) as session:
                    await enqueue_email(session, asha(tenant_id), run_id, call_id, request, now=now)
        mailer = MockMailer()

        # Two workers' dispatchers at the same moment: SKIP LOCKED keeps them apart.
        tried = await asyncio.gather(
            dispatch_emails(w.sessions, mailer), dispatch_emails(w.sessions, mailer)
        )

        assert sum(tried) == 4
        assert len(mailer.attempts) == len(set(mailer.attempts)) == 4  # none sent twice
        for tenant_id in (ALPHA, BETA):
            statuses = await w.rows(tenant_id, "SELECT status FROM email_outbox")
            assert [row.status for row in statuses] == ["sent", "sent"]
        assert await dispatch_emails(w.sessions, mailer) == 0

    play(scenario)
