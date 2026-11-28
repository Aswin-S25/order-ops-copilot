import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import AuthContext
from db.models import Order, Shipment, ShipmentEvent
from services.orders import visible_orders


@dataclass(frozen=True)
class ShipmentDetails:
    shipment: Shipment
    events: list[ShipmentEvent]


async def get_shipments(
    session: AsyncSession, auth: AuthContext, order_id: uuid.UUID
) -> list[ShipmentDetails] | None:
    """The order's shipments, newest first; None if the order does not exist for this caller.

    An order may have several shipments (split deliveries), and a visible order with no
    shipment yet has an empty list, which is a different answer from "no such order".
    """
    order = await session.scalar(visible_orders(auth).where(Order.id == order_id))
    if order is None:
        return None
    shipments = list(
        await session.scalars(
            select(Shipment)
            .where(Shipment.tenant_id == auth.tenant_id, Shipment.order_id == order.id)
            .order_by(Shipment.created_at.desc(), Shipment.id.desc())
        )
    )

    events: dict[uuid.UUID, list[ShipmentEvent]] = {s.id: [] for s in shipments}
    if shipments:
        for event in await session.scalars(
            select(ShipmentEvent)
            .where(
                ShipmentEvent.tenant_id == auth.tenant_id,
                ShipmentEvent.shipment_id.in_(list(events)),
            )
            .order_by(ShipmentEvent.occurred_at.desc(), ShipmentEvent.id.desc())
        ):
            events[event.shipment_id].append(event)
    return [ShipmentDetails(shipment=s, events=events[s.id]) for s in shipments]
