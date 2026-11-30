"""Refund eligibility and the refundable remainder (ADR-0012, architecture.md §10).

The rules are pure functions over already-loaded rows, so every rule is unit-tested
without a database, and Step 3.3 can re-run them inside its locked transaction.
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
    Order,
    OrderStatus,
    Refund,
    RefundReason,
    RefundStatus,
    Shipment,
    ShipmentStatus,
)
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


async def get_refund_eligibility(
    session: AsyncSession, auth: AuthContext, order_id: uuid.UUID, *, now: datetime
) -> Eligibility | None:
    """None if the order does not exist for this caller."""
    order = await session.scalar(visible_orders(auth).where(Order.id == order_id))
    if order is None:
        return None
    shipments = await session.scalars(
        select(Shipment).where(Shipment.tenant_id == auth.tenant_id, Shipment.order_id == order.id)
    )
    refunds = await session.scalars(
        select(Refund).where(Refund.tenant_id == auth.tenant_id, Refund.order_id == order.id)
    )
    return assess_eligibility(order, list(shipments), list(refunds), now=now)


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
