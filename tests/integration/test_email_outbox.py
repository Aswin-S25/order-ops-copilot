"""enqueue_email against real rows: once per call, and only to allowed recipients."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import AuthContext
from db.engine import create_engine
from db.models import UserRole
from db.seed import seed_id
from db.session import create_session_factory, tenant_session
from services.email import EmailRefusal, EmailRefused, EmailRequest, QueuedEmail, enqueue_email
from services.keys import idempotency_key
from tests.support import add_run, integration_settings, query_as_tenant, seed_test_database

pytestmark = pytest.mark.integration

ALPHA = "alpha-market"
ROLES = {"asha": UserRole.BUYER, "ravi": UserRole.BUYER, "meera": UserRole.SUPPORT}
HOLD = 0.3  # seconds the second transaction is given to get past a missing conflict guard


@pytest.fixture(scope="module", autouse=True)
def seeded_test_database() -> None:
    seed_test_database("email-outbox-test-password")


def caller(handle: str, slug: str = ALPHA) -> AuthContext:
    return AuthContext.for_user(seed_id(slug, "user", handle), seed_id(slug), ROLES[handle])


def email(to: str, body: str = "Your refund is on its way.") -> EmailRequest:
    return EmailRequest(to=to, subject="About your order", body=body)


def run[T](body: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]]) -> T:
    async def main() -> T:
        engine = create_engine(integration_settings())
        try:
            return await body(create_session_factory(engine))
        finally:
            await engine.dispose()

    return asyncio.run(main())


async def enqueue_in(
    sessions: async_sessionmaker[AsyncSession],
    auth: AuthContext,
    run_id: uuid.UUID,
    call_id: str,
    request: EmailRequest,
    *,
    now: datetime | None = None,
) -> QueuedEmail:
    """One send_email call queued in its own transaction, as the worker will run it."""
    async with tenant_session(sessions, auth.tenant_id) as session:
        return await enqueue_email(
            session, auth, run_id, call_id, request, now=now or datetime.now(UTC)
        )


def enqueue(
    auth: AuthContext,
    run_id: uuid.UUID,
    call_id: str,
    request: EmailRequest,
    *,
    now: datetime | None = None,
) -> QueuedEmail:
    return run(lambda sessions: enqueue_in(sessions, auth, run_id, call_id, request, now=now))


def refused(auth: AuthContext, request: EmailRequest) -> EmailRefusal:
    with pytest.raises(EmailRefused) as refusal:
        enqueue(auth, add_run(ALPHA, "meera"), "call_1", request)
    return refusal.value.refusal


def emails_of(run_id: uuid.UUID) -> list[Any]:
    return query_as_tenant(
        seed_id(ALPHA), "SELECT id FROM email_outbox WHERE run_id = :run_id", run_id=run_id
    )


def set_active(handle: str, active: bool) -> None:
    query_as_tenant(
        seed_id(ALPHA),
        "UPDATE users SET is_active = :active WHERE id = :id RETURNING id",
        active=active,
        id=seed_id(ALPHA, "user", handle),
    )


def test_an_email_is_queued_once_per_call() -> None:
    run_id = add_run(ALPHA, "asha")
    now = datetime.now(UTC)

    first = enqueue(caller("asha"), run_id, "call_1", email("asha@example.com"), now=now)
    again = enqueue(caller("asha"), run_id, "call_1", email("asha@example.com"))

    [row] = query_as_tenant(
        seed_id(ALPHA),
        "SELECT idempotency_key, recipient_id, to_address, template, payload, status,"
        " attempts, next_attempt_at, sent_at FROM email_outbox WHERE id = :id",
        id=first.email_id,
    )
    assert tuple(row) == (
        idempotency_key(run_id, "call_1"),
        seed_id(ALPHA, "user", "asha"),
        "asha@example.com",
        "message",
        {"subject": "About your order", "body": "Your refund is on its way."},
        "pending",
        0,
        now,
        None,
    )
    assert (first.replayed, again) == (False, QueuedEmail(**{**first.__dict__, "replayed": True}))
    assert [row.id for row in emails_of(run_id)] == [first.email_id]


def test_the_same_call_with_a_different_email_is_refused() -> None:
    run_id = add_run(ALPHA, "asha")
    first = enqueue(caller("asha"), run_id, "call_1", email("asha@example.com"))

    with pytest.raises(EmailRefused) as refusal:
        enqueue(caller("asha"), run_id, "call_1", email("asha@example.com", body="Changed."))
    assert refusal.value.refusal == EmailRefusal.KEY_REUSED
    assert [row.id for row in emails_of(run_id)] == [first.email_id]


@pytest.mark.security
@pytest.mark.parametrize(
    ("sender", "to"),
    [
        pytest.param("asha", "ravi@example.com", id="buyer-to-another-buyer"),
        pytest.param("asha", "meera@example.com", id="buyer-to-staff"),
        pytest.param("asha", "attacker@evil.example", id="buyer-to-outsider"),
        pytest.param("meera", "attacker@evil.example", id="staff-to-outsider"),
    ],
)
def test_email_to_anyone_not_allowed_is_refused(sender: str, to: str) -> None:
    assert refused(caller(sender), email(to)) == EmailRefusal.RECIPIENT_NOT_ALLOWED


@pytest.mark.parametrize(
    ("sender", "to", "recipient"),
    [
        pytest.param("asha", " ASHA@Example.com ", "asha", id="buyer-to-self"),
        pytest.param("meera", "ravi@example.com", "ravi", id="staff-to-buyer"),
    ],
)
def test_allowed_recipients_receive_the_email(sender: str, to: str, recipient: str) -> None:
    queued = enqueue(caller(sender), add_run(ALPHA, sender), "call_1", email(to))
    assert queued.recipient_id == seed_id(ALPHA, "user", recipient)


@pytest.mark.security
def test_the_recipient_is_always_a_user_of_the_senders_tenant() -> None:
    # asha@example.com exists in both tenants; Beta's staff reaches only Beta's asha.
    beta_meera = caller("meera", "beta-bazaar")
    run_id = add_run("beta-bazaar", "meera")
    queued = enqueue(beta_meera, run_id, "call_1", email("asha@example.com"))
    assert queued.recipient_id == seed_id("beta-bazaar", "user", "asha")


@pytest.mark.security
def test_a_deactivated_user_cannot_be_emailed_but_a_replay_still_answers() -> None:
    run_id = add_run(ALPHA, "meera")
    first = enqueue(caller("meera"), run_id, "call_1", email("ravi@example.com"))

    set_active("ravi", False)
    try:
        assert refused(caller("meera"), email("ravi@example.com")) == (
            EmailRefusal.RECIPIENT_NOT_ALLOWED
        )
        # The call already queued its email before ravi was deactivated: report it again.
        again = enqueue(caller("meera"), run_id, "call_1", email("ravi@example.com"))
    finally:
        set_active("ravi", True)
    assert (again.email_id, again.replayed) == (first.email_id, True)


async def race(
    sessions: async_sessionmaker[AsyncSession], run_id: uuid.UUID
) -> tuple[QueuedEmail, bool, QueuedEmail | BaseException]:
    """Queue the call and, before that commits, queue it again in another transaction."""
    auth, request = caller("asha"), email("asha@example.com")
    async with tenant_session(sessions, auth.tenant_id) as session:
        first = await enqueue_email(session, auth, run_id, "call_1", request, now=datetime.now(UTC))
        waiting = asyncio.create_task(enqueue_in(sessions, auth, run_id, "call_1", request))
        await asyncio.sleep(HOLD)
        blocked = not waiting.done()
    [outcome] = await asyncio.gather(waiting, return_exceptions=True)
    return first, blocked, outcome


def test_concurrent_queueing_of_one_call_writes_one_email() -> None:
    run_id = add_run(ALPHA, "asha")

    first, blocked, outcome = run(lambda sessions: race(sessions, run_id))

    # The second waited on the unique key, inserted nothing and found the first email.
    assert blocked
    assert outcome == QueuedEmail(**{**first.__dict__, "replayed": True})
    assert [row.id for row in emails_of(run_id)] == [first.email_id]
