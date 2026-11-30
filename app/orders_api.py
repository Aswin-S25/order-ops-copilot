"""The /orders endpoints (api.md): order reads, shipments and refund eligibility."""

import base64
import binascii
import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.auth import AuthContext, Scope
from app.dependencies import DbSessionsDep, require_scope
from app.errors import InvalidRequestError, NotFoundError
from app.schemas import Money
from db.models import Order, OrderStatus, RefundReason, ShipmentStatus
from db.session import tenant_session
from services import orders, refunds, shipments
from services.orders import OrderDetails, OrderPosition
from services.refunds import Ineligibility
from services.shipments import ShipmentDetails

router = APIRouter(prefix="/orders", tags=["orders"])

OrderReader = Annotated[AuthContext, Depends(require_scope(Scope.ORDERS_READ))]
ShipmentReader = Annotated[AuthContext, Depends(require_scope(Scope.SHIPMENTS_READ))]
EligibilityReader = Annotated[AuthContext, Depends(require_scope(Scope.REFUNDS_ELIGIBILITY))]


class OrderItemResponse(BaseModel):
    sku: str
    name: str
    quantity: int
    unit_price: Money


def summary_fields(order: Order) -> dict[str, Any]:
    """The fields an order shows in a list; the detail view adds its items."""
    return {
        "id": order.id,
        "order_number": order.order_number,
        "buyer_id": order.buyer_id,
        "seller_name": order.seller_name,
        "status": order.status,
        "total": Money(amount_minor=order.total_minor, currency=order.currency),
        "placed_at": order.placed_at,
        "delivered_at": order.delivered_at,
    }


class OrderSummaryResponse(BaseModel):
    id: uuid.UUID
    order_number: str
    buyer_id: uuid.UUID
    seller_name: str
    status: OrderStatus
    total: Money
    placed_at: datetime
    delivered_at: datetime | None

    @classmethod
    def from_order(cls, order: Order) -> "OrderSummaryResponse":
        return cls(**summary_fields(order))


class OrderResponse(OrderSummaryResponse):
    items: list[OrderItemResponse]

    @classmethod
    def from_details(cls, details: OrderDetails) -> "OrderResponse":
        return cls(
            **summary_fields(details.order),
            items=[
                OrderItemResponse(
                    sku=item.sku,
                    name=item.name,
                    quantity=item.quantity,
                    unit_price=Money(amount_minor=item.unit_price_minor, currency=item.currency),
                )
                for item in details.items
            ],
        )


class OrderPageResponse(BaseModel):
    orders: list[OrderSummaryResponse]
    next_cursor: str | None


class ShipmentEventResponse(BaseModel):
    occurred_at: datetime
    status: str
    location: str | None
    description: str | None


class ShipmentResponse(BaseModel):
    carrier: str
    tracking_number: str
    status: ShipmentStatus
    eta: datetime | None
    last_event_at: datetime | None
    events: list[ShipmentEventResponse]

    @classmethod
    def from_details(cls, details: ShipmentDetails) -> "ShipmentResponse":
        shipment = details.shipment
        return cls(
            carrier=shipment.carrier,
            tracking_number=shipment.tracking_number,
            status=shipment.status,
            eta=shipment.eta,
            last_event_at=shipment.last_event_at,
            events=[
                ShipmentEventResponse(
                    occurred_at=event.occurred_at,
                    status=event.status,
                    location=event.location,
                    description=event.description,
                )
                for event in details.events
            ],
        )


class OrderShipmentsResponse(BaseModel):
    order_id: uuid.UUID
    shipments: list[ShipmentResponse]


class RefundEligibilityResponse(BaseModel):
    order_id: uuid.UUID
    eligible: bool
    reason: Ineligibility | None
    refund_reasons: list[RefundReason]
    refundable_remainder: Money


def encode_cursor(position: OrderPosition) -> str:
    raw = json.dumps([position.placed_at.isoformat(), str(position.order_id)])
    return base64.urlsafe_b64encode(raw.encode()).decode()


def decode_cursor(cursor: str) -> OrderPosition:
    # Opaque to clients, but not secret: it is only a position. The ownership filter
    # still applies to every page, so an edited cursor can only move within your orders.
    try:
        placed_at, order_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        position = OrderPosition(
            placed_at=datetime.fromisoformat(placed_at), order_id=uuid.UUID(order_id)
        )
    except (binascii.Error, UnicodeError, ValueError, TypeError) as exc:
        raise InvalidRequestError("Invalid cursor.") from exc
    if position.placed_at.tzinfo is None:
        raise InvalidRequestError("Invalid cursor.")
    return position


@router.get("")
async def list_orders(
    auth: OrderReader,
    sessions: DbSessionsDep,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> OrderPageResponse:
    # Decoded before the database is touched: a bad cursor costs nothing.
    after = decode_cursor(cursor) if cursor is not None else None
    async with tenant_session(sessions, auth.tenant_id) as session:
        page = await orders.list_recent_orders(session, auth, limit=limit, after=after)
    return OrderPageResponse(
        orders=[OrderSummaryResponse.from_order(order) for order in page.orders],
        next_cursor=encode_cursor(page.next_after) if page.next_after else None,
    )


@router.get("/{order_id}")
async def get_order(
    order_id: uuid.UUID, auth: OrderReader, sessions: DbSessionsDep
) -> OrderResponse:
    # The tenant comes from the verified token, never from the request.
    async with tenant_session(sessions, auth.tenant_id) as session:
        details = await orders.get_order(session, auth, order_id)
    if details is None:
        # Not yours, another tenant's, or no such order: one answer, so ids reveal nothing.
        raise NotFoundError("Order not found.")
    return OrderResponse.from_details(details)


@router.get("/{order_id}/shipments")
async def get_shipments(
    order_id: uuid.UUID, auth: ShipmentReader, sessions: DbSessionsDep
) -> OrderShipmentsResponse:
    async with tenant_session(sessions, auth.tenant_id) as session:
        found = await shipments.get_shipments(session, auth, order_id)
    if found is None:
        raise NotFoundError("Order not found.")
    return OrderShipmentsResponse(
        order_id=order_id, shipments=[ShipmentResponse.from_details(d) for d in found]
    )


@router.get("/{order_id}/refund-eligibility")
async def get_refund_eligibility(
    order_id: uuid.UUID, auth: EligibilityReader, sessions: DbSessionsDep
) -> RefundEligibilityResponse:
    async with tenant_session(sessions, auth.tenant_id) as session:
        found = await refunds.get_refund_eligibility(session, auth, order_id, now=datetime.now(UTC))
    if found is None:
        raise NotFoundError("Order not found.")
    return RefundEligibilityResponse(
        order_id=order_id,
        eligible=found.eligible,
        reason=found.reason,
        refund_reasons=list(found.refund_reasons),
        refundable_remainder=Money(
            amount_minor=found.refundable_remainder, currency=found.currency
        ),
    )
