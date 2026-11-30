"""execute_refund against real rows: once only, only as approved, serialised per order."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db.engine import create_engine
from db.models import ApprovalStatus, RefundReason
from db.seed import seed_id
from db.session import create_session_factory, tenant_session
from services.keys import idempotency_key
from services.refunds import (
    ExecutedRefund,
    RefundRefused,
    RefundRequest,
    Refusal,
    execute_refund,
)
from tests.support import (
    RefundCall,
    add_refund_call,
    integration_settings,
    query_as_tenant,
    seed_test_database,
)

pytestmark = pytest.mark.integration

ALPHA, BETA = "alpha-market", "beta-bazaar"
HOLD = 0.3  # seconds the second transaction is given to get past a lock that is missing


@pytest.fixture(scope="module", autouse=True)
def seeded_test_database() -> None:
    seed_test_database("refund-execution-test-password")


def request(
    slug: str,
    order_number: str,
    amount_minor: int,
    reason: RefundReason = RefundReason.DAMAGED,
    currency: str = "INR",
) -> RefundRequest:
    return RefundRequest(
        order_id=seed_id(slug, "order", order_number),
        amount_minor=amount_minor,
        currency=currency,
        reason=reason,
    )


async def execute_in(
    sessions: async_sessionmaker[AsyncSession],
    call: RefundCall,
    request: RefundRequest | None = None,
    *,
    tenant_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> ExecutedRefund:
    """One execution in its own transaction, as the worker will run it."""
    async with tenant_session(sessions, tenant_id or call.tenant_id) as session:
        return await execute_refund(
            session,
            tenant_id or call.tenant_id,
            call.run_id,
            call.call_id,
            request or call.request,
            now=now or datetime.now(UTC),
        )


def run[T](body: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]]) -> T:
    async def main() -> T:
        engine = create_engine(integration_settings())
        try:
            return await body(create_session_factory(engine))
        finally:
            await engine.dispose()

    return asyncio.run(main())


def execute(
    call: RefundCall, request: RefundRequest | None = None, **kwargs: Any
) -> ExecutedRefund:
    return run(lambda sessions: execute_in(sessions, call, request, **kwargs))


def refused(call: RefundCall, request: RefundRequest | None = None, **kwargs: Any) -> Refusal:
    with pytest.raises(RefundRefused) as refusal:
        execute(call, request, **kwargs)
    return refusal.value.refusal


def approval_status(call: RefundCall) -> str:
    [(status,)] = query_as_tenant(
        call.tenant_id, "SELECT status FROM approvals WHERE id = :id", id=call.approval_id
    )
    return status


def refunds_of(call: RefundCall) -> list[Any]:
    return query_as_tenant(
        call.tenant_id,
        "SELECT id, amount_minor FROM refunds WHERE created_by_run_id = :run_id",
        run_id=call.run_id,
    )


def assert_nothing_written(call: RefundCall, status: ApprovalStatus) -> None:
    assert (approval_status(call), refunds_of(call)) == (status, [])


def test_an_approved_refund_is_made_and_its_approval_used_up() -> None:
    call = add_refund_call(ALPHA, request(ALPHA, "ORD-1001", 1_000_00))
    now = datetime.now(UTC)

    done = execute(call, now=now)

    assert done == ExecutedRefund(
        refund_id=done.refund_id,
        order_id=call.request.order_id,
        amount_minor=1_000_00,
        currency="INR",
        status="processing",
        replayed=False,
    )
    [refund] = query_as_tenant(
        call.tenant_id,
        "SELECT order_id, amount_minor, currency, reason, status, idempotency_key,"
        " requested_by, approval_id FROM refunds WHERE id = :id",
        id=done.refund_id,
    )
    assert tuple(refund) == (
        call.request.order_id,
        1_000_00,
        "INR",
        "damaged",
        "processing",
        idempotency_key(call.run_id, call.call_id),
        seed_id(ALPHA, "user", "asha"),
        call.approval_id,
    )
    [approval] = query_as_tenant(
        call.tenant_id,
        "SELECT status, consumed_at FROM approvals WHERE id = :id",
        id=call.approval_id,
    )
    assert tuple(approval) == ("consumed", now)
    audit = query_as_tenant(
        call.tenant_id,
        "SELECT action, actor_id, details FROM approval_audit WHERE approval_id = :id",
        id=call.approval_id,
    )
    assert [tuple(row) for row in audit] == [("consumed", None, {"refund_id": str(done.refund_id)})]


def test_executing_a_call_again_returns_the_same_refund() -> None:
    call = add_refund_call(ALPHA, request(ALPHA, "ORD-1008", 500_00))
    first = execute(call)
    # A retry after a crash, even once the approval has expired: the refund is already made.
    again = execute(call, now=call.expires_at + timedelta(days=1))

    assert again == ExecutedRefund(**{**first.__dict__, "replayed": True})
    assert [row.id for row in refunds_of(call)] == [first.refund_id]


@pytest.mark.security
@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"amount_minor": 500_01}, id="amount"),
        pytest.param({"order_id": seed_id(ALPHA, "order", "ORD-1008")}, id="order"),
        pytest.param({"reason": RefundReason.WRONG_ITEM}, id="reason"),
        pytest.param({"currency": "USD"}, id="currency"),
    ],
)
def test_arguments_the_approval_does_not_cover_are_refused(changed: dict[str, Any]) -> None:
    call = add_refund_call(ALPHA, request(ALPHA, "ORD-1001", 500_00))
    tampered = call.request.model_copy(update=changed)

    assert refused(call, tampered) == Refusal.APPROVAL_MISMATCH
    assert_nothing_written(call, ApprovalStatus.APPROVED)
    # Not even a replay: after the real refund is made, the changed call still matches nothing.
    execute(call)
    assert refused(call, tampered) == Refusal.APPROVAL_MISMATCH


@pytest.mark.security
@pytest.mark.parametrize(
    "status",
    [
        ApprovalStatus.PENDING,
        ApprovalStatus.REJECTED,
        ApprovalStatus.EXPIRED,
        ApprovalStatus.CONSUMED,  # used up by something else: no refund of this call exists
    ],
)
def test_an_approval_that_is_not_approved_is_refused(status: ApprovalStatus) -> None:
    call = add_refund_call(ALPHA, request(ALPHA, "ORD-1001", 500_00), approval_status=status)
    assert refused(call) == Refusal.APPROVAL_NOT_APPROVED
    assert_nothing_written(call, status)


@pytest.mark.security
def test_an_approval_expires_at_its_expiry_time() -> None:
    call = add_refund_call(ALPHA, request(ALPHA, "ORD-1003", 100_00, RefundReason.NOT_DELIVERED))

    assert refused(call, now=call.expires_at) == Refusal.APPROVAL_EXPIRED
    assert_nothing_written(call, ApprovalStatus.APPROVED)
    assert execute(call, now=call.expires_at - timedelta(microseconds=1)).replayed is False


@pytest.mark.security
def test_a_call_of_another_tenant_or_an_unknown_call_is_not_found() -> None:
    call = add_refund_call(ALPHA, request(ALPHA, "ORD-1001", 500_00))
    unknown = RefundCall(**{**call.__dict__, "call_id": f"call_{uuid.uuid4().hex}"})

    assert refused(call, tenant_id=seed_id(BETA)) == Refusal.APPROVAL_NOT_FOUND
    assert refused(unknown) == Refusal.APPROVAL_NOT_FOUND
    assert_nothing_written(call, ApprovalStatus.APPROVED)


@pytest.mark.security
@pytest.mark.parametrize("person", ["asha", "meera"], ids=["requester", "approver"])
def test_a_deactivated_requester_or_approver_voids_the_approval(person: str) -> None:
    call = add_refund_call(ALPHA, request(ALPHA, "ORD-1001", 500_00))
    tenant_id, user_id = seed_id(ALPHA), seed_id(ALPHA, "user", person)
    set_active = "UPDATE users SET is_active = :active WHERE id = :id RETURNING id"

    query_as_tenant(tenant_id, set_active, active=False, id=user_id)
    try:
        assert refused(call) == Refusal.USER_INACTIVE
    finally:
        query_as_tenant(tenant_id, set_active, active=True, id=user_id)
    assert_nothing_written(call, ApprovalStatus.APPROVED)


@pytest.mark.security
def test_a_buyer_is_only_refunded_on_their_own_orders() -> None:
    # ORD-1007 is ravi's. An approval for asha on it should never exist; if one does, it fails.
    lost_parcel = request(ALPHA, "ORD-1007", 500_00, RefundReason.NOT_DELIVERED)
    asha = add_refund_call(ALPHA, lost_parcel)
    staff = add_refund_call(ALPHA, lost_parcel, requester="vikram", approver="meera")

    assert refused(asha) == Refusal.ORDER_NOT_FOUND
    assert_nothing_written(asha, ApprovalStatus.APPROVED)
    assert execute(staff).replayed is False  # support staff act on any order in their tenant


def test_the_order_is_checked_again_when_the_refund_is_made() -> None:
    # Both approved while 3,497.00 was left; whichever runs second no longer fits.
    first = add_refund_call(BETA, request(BETA, "ORD-1001", 2_000_00))
    second = add_refund_call(BETA, request(BETA, "ORD-1001", 2_000_00))

    execute(first)
    assert refused(second) == Refusal.EXCEEDS_REMAINDER
    assert_nothing_written(second, ApprovalStatus.APPROVED)


async def race(
    sessions: async_sessionmaker[AsyncSession], first: RefundCall, second: RefundCall
) -> tuple[ExecutedRefund, bool, ExecutedRefund | BaseException]:
    """Execute `first` and, before it commits, start `second` in another transaction."""
    async with tenant_session(sessions, first.tenant_id) as session:
        done = await execute_refund(
            session,
            first.tenant_id,
            first.run_id,
            first.call_id,
            first.request,
            now=datetime.now(UTC),
        )
        waiting = asyncio.create_task(execute_in(sessions, second))
        await asyncio.sleep(HOLD)
        blocked = not waiting.done()
    [outcome] = await asyncio.gather(waiting, return_exceptions=True)
    return done, blocked, outcome


def test_concurrent_refunds_on_one_order_are_serialised() -> None:
    first = add_refund_call(BETA, request(BETA, "ORD-1003", 2_000_00, RefundReason.NOT_DELIVERED))
    second = add_refund_call(BETA, request(BETA, "ORD-1003", 2_000_00, RefundReason.NOT_DELIVERED))

    done, blocked, outcome = run(lambda sessions: race(sessions, first, second))

    # The second waited for the first to commit, then saw only 450.00 left.
    assert blocked
    assert isinstance(outcome, RefundRefused)
    assert outcome.refusal == Refusal.EXCEEDS_REMAINDER
    assert [row.id for row in refunds_of(first) + refunds_of(second)] == [done.refund_id]


def test_concurrent_executions_of_one_call_make_one_refund() -> None:
    call = add_refund_call(BETA, request(BETA, "ORD-1008", 500_00))

    done, blocked, outcome = run(lambda sessions: race(sessions, call, call))

    assert blocked
    assert outcome == ExecutedRefund(**{**done.__dict__, "replayed": True})
    assert [row.id for row in refunds_of(call)] == [done.refund_id]
