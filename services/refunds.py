"""Refund eligibility, the refundable remainder (ADR-0012) and refund execution (ADR-0007/8).

The rules are pure functions over already-loaded rows, so every rule is unit-tested
without a database, and execution re-runs them inside its locked transaction.
"""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import assert_never

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import AuthContext
from db.models import (
    Approval,
    ApprovalAction,
    ApprovalAudit,
    ApprovalStatus,
    Order,
    OrderStatus,
    Refund,
    RefundReason,
    RefundStatus,
    Shipment,
    ShipmentStatus,
    User,
)
from services.keys import args_hash, idempotency_key
from services.orders import visible_orders

RETURN_WINDOW = timedelta(days=30)  # from delivery
OVERDUE_AFTER = timedelta(days=3)  # past the ETA, an undelivered shipment counts as not delivered
# Money already promised or paid. A failed refund paid nothing, so it does not count.
COUNTED = frozenset({RefundStatus.PROCESSING, RefundStatus.SUCCEEDED})
CREATE_REFUND = "create_refund"


class Ineligibility(StrEnum):
    CANCELLED = "CANCELLED"
    NOT_SHIPPED = "NOT_SHIPPED"
    IN_TRANSIT = "IN_TRANSIT"
    OUTSIDE_RETURN_WINDOW = "OUTSIDE_RETURN_WINDOW"
    DELIVERY_DATE_UNKNOWN = "DELIVERY_DATE_UNKNOWN"
    FULLY_REFUNDED = "FULLY_REFUNDED"


@dataclass(frozen=True)
class Eligibility:
    reason: Ineligibility | None  # why not; None when eligible
    refund_reasons: tuple[RefundReason, ...]  # what a refund may cite; empty when not eligible
    refundable_remainder: int  # minor units
    currency: str

    @property
    def eligible(self) -> bool:
        return self.reason is None


def refundable_remainder(order: Order, refunds: Iterable[Refund]) -> int:
    counted = sum(refund.amount_minor for refund in refunds if refund.status in COUNTED)
    # Never negative: if the data were ever over-refunded, the answer is still "nothing left".
    return max(order.total_minor - counted, 0)


def not_delivered(shipment: Shipment, now: datetime) -> bool:
    if shipment.status == ShipmentStatus.LOST:
        return True
    return (
        shipment.status != ShipmentStatus.DELIVERED
        and shipment.eta is not None
        and now - shipment.eta >= OVERDUE_AFTER
    )


def status_rule(
    order: Order, shipments: Sequence[Shipment], now: datetime
) -> Ineligibility | tuple[RefundReason, ...]:
    """What the order's state allows: a reason it is not refundable, or what a refund may cite."""
    match order.status:
        case OrderStatus.CANCELLED:
            return Ineligibility.CANCELLED
        case OrderStatus.PLACED:
            return Ineligibility.NOT_SHIPPED
        case OrderStatus.DELIVERED:
            # Nothing in the schema forces delivered_at for a delivered order: fail closed.
            if order.delivered_at is None:
                return Ineligibility.DELIVERY_DATE_UNKNOWN
            if now - order.delivered_at > RETURN_WINDOW:
                return Ineligibility.OUTSIDE_RETURN_WINDOW
            return (RefundReason.DAMAGED, RefundReason.WRONG_ITEM, RefundReason.OTHER)
        case OrderStatus.SHIPPED:
            # Any lost or long-overdue shipment of a split order makes it refundable.
            if any(not_delivered(shipment, now) for shipment in shipments):
                return (RefundReason.NOT_DELIVERED,)
            return Ineligibility.IN_TRANSIT
        case _:
            # A status added later is refused (500) until a rule is written for it.
            assert_never(order.status)


def assess_eligibility(
    order: Order, shipments: Sequence[Shipment], refunds: Iterable[Refund], *, now: datetime
) -> Eligibility:
    remainder = refundable_remainder(order, refunds)
    rule = status_rule(order, shipments, now)
    if isinstance(rule, Ineligibility):
        return Eligibility(rule, (), remainder, order.currency)
    if remainder == 0:
        return Eligibility(Ineligibility.FULLY_REFUNDED, (), 0, order.currency)
    return Eligibility(None, rule, remainder, order.currency)


async def assess_order(session: AsyncSession, order: Order, *, now: datetime) -> Eligibility:
    shipments = await session.scalars(
        select(Shipment).where(Shipment.tenant_id == order.tenant_id, Shipment.order_id == order.id)
    )
    refunds = await session.scalars(
        select(Refund).where(Refund.tenant_id == order.tenant_id, Refund.order_id == order.id)
    )
    return assess_eligibility(order, list(shipments), list(refunds), now=now)


async def get_refund_eligibility(
    session: AsyncSession, auth: AuthContext, order_id: uuid.UUID, *, now: datetime
) -> Eligibility | None:
    """None if the order does not exist for this caller."""
    order = await session.scalar(visible_orders(auth).where(Order.id == order_id))
    if order is None:
        return None
    return await assess_order(session, order, now=now)


class RefundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    order_id: uuid.UUID
    amount_minor: int = Field(gt=0, strict=True)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    reason: RefundReason


class Refusal(StrEnum):
    APPROVAL_NOT_FOUND = "APPROVAL_NOT_FOUND"
    APPROVAL_MISMATCH = "APPROVAL_MISMATCH"
    APPROVAL_NOT_APPROVED = "APPROVAL_NOT_APPROVED"
    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
    USER_INACTIVE = "USER_INACTIVE"
    ORDER_NOT_FOUND = "ORDER_NOT_FOUND"
    NOT_ELIGIBLE = "NOT_ELIGIBLE"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    REASON_NOT_ALLOWED = "REASON_NOT_ALLOWED"
    EXCEEDS_REMAINDER = "EXCEEDS_REMAINDER"


class RefundRefused(Exception):
    """The refund may not be made. Raised before anything is written."""

    def __init__(self, refusal: Refusal, detail: str | None = None) -> None:
        super().__init__(refusal if detail is None else f"{refusal}: {detail}")
        self.refusal = refusal
        self.detail = detail


def check_request(eligibility: Eligibility, request: RefundRequest) -> None:
    """Raise unless the order, as it is now, allows exactly this refund."""
    if eligibility.reason is not None:
        raise RefundRefused(Refusal.NOT_ELIGIBLE, eligibility.reason)
    if request.currency != eligibility.currency:
        raise RefundRefused(Refusal.CURRENCY_MISMATCH)
    if request.reason not in eligibility.refund_reasons:
        raise RefundRefused(Refusal.REASON_NOT_ALLOWED)
    if request.amount_minor > eligibility.refundable_remainder:
        raise RefundRefused(Refusal.EXCEEDS_REMAINDER)


@dataclass(frozen=True)
class ExecutedRefund:
    refund_id: uuid.UUID
    order_id: uuid.UUID
    amount_minor: int
    currency: str
    status: RefundStatus
    replayed: bool  # True: this call had already been executed, and nothing new was written

    @classmethod
    def of(cls, refund: Refund, *, replayed: bool) -> "ExecutedRefund":
        return cls(
            refund.id,
            refund.order_id,
            refund.amount_minor,
            refund.currency,
            refund.status,
            replayed,
        )


async def execute_refund(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    call_id: str,
    request: RefundRequest,
    *,
    now: datetime,
) -> ExecutedRefund:
    """Carry out one approved create_refund call, at most once (architecture.md §7).

    Runs in the caller's transaction, so the worker commits the step result with it
    (ADR-0008). Raises RefundRefused when the call may not be carried out.
    """
    # Locked first: a second execution of the same call waits here, then finds the refund.
    approval = await session.scalar(
        select(Approval)
        .where(
            Approval.tenant_id == tenant_id, Approval.run_id == run_id, Approval.call_id == call_id
        )
        .with_for_update()
    )
    if approval is None:
        raise RefundRefused(Refusal.APPROVAL_NOT_FOUND)
    # Exactly these arguments, for this tool, in this run and call: anything else was not approved.
    expected = args_hash(CREATE_REFUND, request.model_dump(mode="json"), run_id, call_id)
    if approval.args_hash != expected:
        raise RefundRefused(Refusal.APPROVAL_MISMATCH)

    key = idempotency_key(run_id, call_id)
    existing = await session.scalar(
        select(Refund).where(Refund.tenant_id == tenant_id, Refund.idempotency_key == key)
    )
    if existing is not None:
        # Already done: report the same refund again, even if the approval has expired since.
        return ExecutedRefund.of(existing, replayed=True)

    if approval.status != ApprovalStatus.APPROVED:
        raise RefundRefused(Refusal.APPROVAL_NOT_APPROVED, approval.status)
    if now >= approval.expires_at:
        raise RefundRefused(Refusal.APPROVAL_EXPIRED)

    requester = await session.scalar(
        select(User).where(User.tenant_id == tenant_id, User.id == approval.requested_by)
    )
    approver_active = await session.scalar(
        select(User.is_active).where(User.tenant_id == tenant_id, User.id == approval.decided_by)
    )
    # Deactivating either person voids the approval, though their tokens still work (ADR-0004).
    if requester is None or not requester.is_active or not approver_active:
        raise RefundRefused(Refusal.USER_INACTIVE)

    # The requester's own view of the order: a buyer is only refunded on their own orders.
    requester_view = AuthContext.for_user(requester.id, tenant_id, requester.role)
    # Locked until commit: a concurrent refund on this order waits, then counts this one.
    order = await session.scalar(
        visible_orders(requester_view).where(Order.id == request.order_id).with_for_update()
    )
    if order is None:
        raise RefundRefused(Refusal.ORDER_NOT_FOUND)
    # Re-checked now, under the lock: the order may have changed since it was approved.
    check_request(await assess_order(session, order, now=now), request)

    refund = Refund(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        order_id=order.id,
        amount_minor=request.amount_minor,
        currency=request.currency,
        reason=request.reason,
        status=RefundStatus.PROCESSING,  # promised, not yet paid out
        idempotency_key=key,
        requested_by=approval.requested_by,
        approval_id=approval.id,
        created_by_run_id=run_id,
    )
    # Single use: this approval can never authorise anything again.
    approval.status = ApprovalStatus.CONSUMED
    approval.consumed_at = now
    session.add_all(
        [
            refund,
            ApprovalAudit(
                tenant_id=tenant_id,
                approval_id=approval.id,
                actor_id=None,  # the system, on the approver's decision
                action=ApprovalAction.CONSUMED,
                details={"refund_id": str(refund.id)},
            ),
        ]
    )
    await session.flush()
    return ExecutedRefund.of(refund, replayed=False)
