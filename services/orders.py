import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Select, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import AuthContext
from db.models import Order, OrderItem, UserRole


@dataclass(frozen=True)
class OrderDetails:
    order: Order
    items: list[OrderItem]


@dataclass(frozen=True)
class OrderPosition:
    placed_at: datetime
    order_id: uuid.UUID


@dataclass(frozen=True)
class OrderPage:
    orders: list[Order]
    next_after: OrderPosition | None


def visible_orders(auth: AuthContext) -> Select[tuple[Order]]:
    query = select(Order).where(Order.tenant_id == auth.tenant_id)
    if auth.role is not UserRole.SUPPORT:
        query = query.where(Order.buyer_id == auth.user_id)
    return query


async def get_order(
    session: AsyncSession, auth: AuthContext, order_id: uuid.UUID
) -> OrderDetails | None:
    order = await session.scalar(visible_orders(auth).where(Order.id == order_id))
    if order is None:
        return None

    items = await session.scalars(
        select(OrderItem)
        .where(OrderItem.tenant_id == auth.tenant_id, OrderItem.order_id == order.id)
        .order_by(OrderItem.sku)
    )

    return OrderDetails(order=order, items=list(items))


async def get_order_by_number(
    session: AsyncSession, auth: AuthContext, order_number: str
) -> OrderDetails | None:
    order_id = await session.scalar(
        visible_orders(auth).where(Order.order_number == order_number).with_only_columns(Order.id)
    )
    return None if order_id is None else await get_order(session, auth, order_id)


async def list_recent_orders(
    session: AsyncSession, auth: AuthContext, *, limit: int, after: OrderPosition | None = None
) -> OrderPage:

    query = visible_orders(auth).order_by(Order.placed_at.desc(), Order.id.desc())
    if after is not None:
        query = query.where(
            tuple_(Order.placed_at, Order.id) < tuple_(after.placed_at, after.order_id)
        )

    found = list(await session.scalars(query.limit(limit + 1)))
    if len(found) <= limit:
        return OrderPage(orders=found, next_after=None)
    last = found[limit - 1]
    return OrderPage(
        orders=found[:limit], next_after=OrderPosition(placed_at=last.placed_at, order_id=last.id)
    )
