"""Shipment reads, and refreshing them from the carrier (Step 3.5)."""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import AuthContext
from db.models import Order, OrderStatus, Shipment, ShipmentEvent, ShipmentStatus
from db.session import tenant_session
from services.carrier import CarrierClient, CarrierStatus, Tracking
from services.orders import visible_orders

# The carrier's words for where a parcel is, in ours. Every carrier status has an entry.
SHIPMENT_STATUS = {
    CarrierStatus.LABEL_CREATED: ShipmentStatus.LABEL_CREATED,
    CarrierStatus.PICKED_UP: ShipmentStatus.IN_TRANSIT,
    CarrierStatus.IN_TRANSIT: ShipmentStatus.IN_TRANSIT,
    CarrierStatus.EXCEPTION: ShipmentStatus.IN_TRANSIT,  # a delay is not a loss
    CarrierStatus.OUT_FOR_DELIVERY: ShipmentStatus.OUT_FOR_DELIVERY,
    CarrierStatus.DELIVERED: ShipmentStatus.DELIVERED,
    CarrierStatus.LOST: ShipmentStatus.LOST,
    CarrierStatus.RETURNED: ShipmentStatus.RETURNED,
}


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


def delivery_time(shipments: Sequence[tuple[ShipmentStatus, datetime | None]]) -> datetime | None:
    """When the whole order arrived: the last delivery, once every shipment has one.

    Each entry is a shipment's status and the time of its DELIVERED event. Without a
    recorded delivery time the answer is None: the return window needs a real date.
    """
    if not shipments or any(status != ShipmentStatus.DELIVERED for status, _ in shipments):
        return None
    times = [at for _, at in shipments]
    if any(at is None for at in times):
        return None
    return max(at for at in times if at is not None)


async def apply_tracking(session: AsyncSession, shipment: Shipment, tracking: Tracking) -> None:
    """Store the carrier events not stored yet, and the carrier's latest status and ETA."""
    known = {
        (event.occurred_at, event.status)
        for event in await session.scalars(
            select(ShipmentEvent).where(
                ShipmentEvent.tenant_id == shipment.tenant_id,
                ShipmentEvent.shipment_id == shipment.id,
            )
        )
    }
    for event in tracking.events:
        key = (event.occurred_at, event.code)
        if key in known:
            continue
        known.add(key)
        session.add(
            ShipmentEvent(
                tenant_id=shipment.tenant_id,
                shipment_id=shipment.id,
                occurred_at=event.occurred_at,
                status=event.code,
                location=event.location,
                description=event.description,  # stored as data; never read as instructions
            )
        )
    shipment.status = SHIPMENT_STATUS[tracking.status]
    shipment.eta = tracking.eta
    shipment.last_event_at = max((at for at, _ in known), default=None)


async def refresh_shipments(
    sessions: async_sessionmaker[AsyncSession],
    auth: AuthContext,
    order_id: uuid.UUID,
    carrier: CarrierClient,
) -> list[ShipmentDetails] | None:
    """Bring the order's shipments up to date with the carrier; None if the order is not visible.

    Raises CarrierError, having written nothing, when the carrier gives no usable answer.
    """
    async with tenant_session(sessions, auth.tenant_id) as session:
        order = await session.scalar(visible_orders(auth).where(Order.id == order_id))
        if order is None:
            return None
        tracked = (
            await session.execute(
                select(Shipment.id, Shipment.tracking_number).where(
                    Shipment.tenant_id == auth.tenant_id, Shipment.order_id == order.id
                )
            )
        ).all()

    # No transaction is open while the carrier answers: with retries that can take seconds.
    updates = {shipment_id: await carrier.track(number) for shipment_id, number in tracked}

    async with tenant_session(sessions, auth.tenant_id) as session:
        # Locked like a refund locks it: refreshes of one order run one at a time, so the
        # check for already-stored events cannot race with another refresh.
        order = await session.scalar(
            visible_orders(auth).where(Order.id == order_id).with_for_update()
        )
        if order is None:
            return None
        shipments = list(
            await session.scalars(
                select(Shipment).where(
                    Shipment.tenant_id == auth.tenant_id, Shipment.order_id == order.id
                )
            )
        )
        for shipment in shipments:
            tracking = updates.get(shipment.id)
            if tracking is not None:  # None: the carrier does not know this number (yet)
                await apply_tracking(session, shipment, tracking)
        await session.flush()

        # When each shipment was delivered, from its latest DELIVERED scan.
        delivered = {
            shipment_id: at
            for shipment_id, at in await session.execute(
                select(ShipmentEvent.shipment_id, func.max(ShipmentEvent.occurred_at))
                .where(
                    ShipmentEvent.tenant_id == auth.tenant_id,
                    ShipmentEvent.shipment_id.in_([s.id for s in shipments]),
                    ShipmentEvent.status == CarrierStatus.DELIVERED,
                )
                .group_by(ShipmentEvent.shipment_id)
            )
        }
        arrived = delivery_time([(s.status, delivered.get(s.id)) for s in shipments])
        if order.status == OrderStatus.SHIPPED and arrived is not None:
            order.status = OrderStatus.DELIVERED
            order.delivered_at = arrived
        return await get_shipments(session, auth, order.id)
