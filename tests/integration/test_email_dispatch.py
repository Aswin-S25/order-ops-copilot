"""deliver_next against real rows: due emails go out once, failures back off, then give up."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import AuthContext
from db.engine import create_engine
from db.models import EmailStatus, UserRole
from db.seed import seed_id
from db.session import create_session_factory, tenant_session
from services.email import EmailRequest, QueuedEmail, deliver_next, enqueue_email
from tests.support import (
    MockMailer,
    add_run,
    integration_settings,
    query_as_tenant,
    seed_test_database,
)

pytestmark = pytest.mark.integration

ALPHA, BETA = "alpha-market", "beta-bazaar"
NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def seeded_test_database() -> None:
    # Fresh for every test: a rescheduled email from one test must not be due in the next.
    seed_test_database("email-dispatch-test-password")


def run[T](body: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]]) -> T:
    async def main() -> T:
        engine = create_engine(integration_settings())
        try:
            return await body(create_session_factory(engine))
        finally:
            await engine.dispose()

    return asyncio.run(main())


def queue(slug: str = ALPHA, call_id: str = "call_1", now: datetime = NOW) -> QueuedEmail:
    """asha emails herself; the email is due at `now`."""
    auth = AuthContext.for_user(seed_id(slug, "user", "asha"), seed_id(slug), UserRole.BUYER)
    request = EmailRequest(to="asha@example.com", subject="Your order", body="It has shipped.")
    run_id = add_run(slug, "asha")

    async def body(sessions: async_sessionmaker[AsyncSession]) -> QueuedEmail:
        async with tenant_session(sessions, auth.tenant_id) as session:
            return await enqueue_email(session, auth, run_id, call_id, request, now=now)

    return run(body)


def deliver(mailer: MockMailer, now: datetime = NOW, slug: str = ALPHA) -> EmailStatus | None:
    return run(lambda sessions: deliver_next(sessions, seed_id(slug), mailer, now=now))


def outbox_row(queued: QueuedEmail, slug: str = ALPHA) -> tuple[Any, ...]:
    [row] = query_as_tenant(
        seed_id(slug),
        "SELECT status, attempts, next_attempt_at, last_error, sent_at"
        " FROM email_outbox WHERE id = :id",
        id=queued.email_id,
    )
    return tuple(row)


def test_a_due_email_is_delivered_once() -> None:
    queued = queue()
    mailer = MockMailer()

    assert deliver(mailer) == EmailStatus.SENT
    assert deliver(mailer) is None  # nothing else is due
    assert outbox_row(queued) == ("sent", 1, NOW, None, NOW)
    [sent] = mailer.delivered.values()
    assert (sent.to_address, sent.payload) == (
        "asha@example.com",
        {"subject": "Your order", "body": "It has shipped."},
    )


def test_an_email_is_not_sent_before_it_is_due() -> None:
    queue()
    mailer = MockMailer()

    assert deliver(mailer, now=NOW - timedelta(microseconds=1)) is None
    assert deliver(mailer, now=NOW) == EmailStatus.SENT


def test_the_longest_waiting_email_goes_first() -> None:
    queue(call_id="call_1", now=NOW)
    older = queue(call_id="call_2", now=NOW - timedelta(minutes=5))
    mailer = MockMailer()

    deliver(mailer)
    assert outbox_row(older)[0] == "sent"
    assert len(mailer.delivered) == 1


def test_a_failed_send_is_retried_later() -> None:
    queued = queue()
    mailer = MockMailer(failures=2)
    second_try = NOW + timedelta(seconds=30)
    third_try = second_try + timedelta(minutes=1)

    assert deliver(mailer) == EmailStatus.PENDING
    assert outbox_row(queued) == ("pending", 1, second_try, "UNAVAILABLE", None)
    assert deliver(mailer, now=second_try - timedelta(microseconds=1)) is None
    assert deliver(mailer, now=second_try) == EmailStatus.PENDING
    assert outbox_row(queued) == ("pending", 2, third_try, "UNAVAILABLE", None)
    assert deliver(mailer, now=third_try) == EmailStatus.SENT
    assert outbox_row(queued) == ("sent", 3, third_try, None, third_try)


def test_delivery_gives_up_after_the_last_attempt() -> None:
    queued = queue()
    mailer = MockMailer(failures=99)
    statuses, now = [], NOW

    for _ in range(5):
        statuses.append(deliver(mailer, now=now))
        now = outbox_row(queued)[2]  # the next attempt's time
    assert statuses == [EmailStatus.PENDING] * 4 + [EmailStatus.FAILED]
    assert outbox_row(queued)[:2] == ("failed", 5)
    assert deliver(mailer, now=now + timedelta(days=1)) is None
    assert mailer.delivered == {}


def test_a_crash_after_sending_does_not_send_a_second_email() -> None:
    queued = queue()

    def crash_once() -> None:
        mailer.after_send = None
        raise RuntimeError("worker died before the commit")

    mailer = MockMailer(after_send=crash_once)

    with pytest.raises(RuntimeError):
        deliver(mailer)
    # The provider sent it, but the outbox never heard: still pending, as if never tried.
    assert outbox_row(queued)[:2] == ("pending", 0)
    assert deliver(mailer) == EmailStatus.SENT
    # Sent twice to the provider, received once: the key is the same both times.
    assert (len(mailer.attempts), len(mailer.delivered)) == (2, 1)


def test_two_dispatchers_deliver_different_emails_at_the_same_time() -> None:
    queue(call_id="call_1")
    queue(call_id="call_2")
    mailer = MockMailer(hold=asyncio.Event())

    async def body(sessions: async_sessionmaker[AsyncSession]) -> tuple[bool, list[Any]]:
        tenant_id = seed_id(ALPHA)
        both = [
            asyncio.create_task(deliver_next(sessions, tenant_id, mailer, now=NOW))
            for _ in range(2)
        ]
        for _ in range(50):
            if len(mailer.attempts) == 2:
                break
            await asyncio.sleep(0.02)
        at_once = len(mailer.attempts) == 2
        assert mailer.hold is not None
        mailer.hold.set()
        return at_once, await asyncio.gather(*both)

    at_once, statuses = run(body)
    # Both reached the provider while neither had finished: each took its own email.
    assert at_once
    assert statuses == [EmailStatus.SENT, EmailStatus.SENT]
    assert len(set(mailer.attempts)) == 2


@pytest.mark.security
def test_a_dispatcher_only_delivers_its_own_tenants_email() -> None:
    queued = queue(ALPHA)
    mailer = MockMailer()

    assert deliver(mailer, slug=BETA) is None
    assert outbox_row(queued)[:2] == ("pending", 0)
    assert mailer.attempts == []
