"""Order engine: places orders from carts and runs every status change through the state
machine, writing an audit row and an outbox event in the same transaction."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.exc import StaleDataError

from app.models import (
    Actor,
    Cart,
    Conversation,
    Order,
    OrderItem,
    OrderStatus,
    OrderStatusHistory,
    OutboxEvent,
    PaymentMethod,
    Restaurant,
)
from app.services import cart as cart_service
from app.services import hours, pos_orders, printing
from app.services.errors import (
    ConcurrencyConflict,
    InvalidTransition,
    NotFoundError,
    RestaurantClosed,
    ValidationFailed,
)
from app.services.money import format_money
from app.services.order_state import STATUS_DESCRIPTIONS, allowed_targets, can_transition


def _event(order: Order, event_type: str, **extra: Any) -> OutboxEvent:
    return OutboxEvent(
        tenant_id=order.tenant_id,
        event_type=event_type,
        aggregate_id=order.id,
        payload={
            "order_id": str(order.id),
            "restaurant_id": str(order.restaurant_id),
            "order_number": order.order_number,
            "status": order.status,
            **extra,
        },
    )


async def _next_order_number(session: AsyncSession, restaurant: Restaurant, business_date: Any) -> int:
    # Serialize number allocation per restaurant for the rest of this transaction.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"order-number:{restaurant.id}"},
    )
    current = await session.scalar(
        select(func.max(Order.order_number)).where(
            Order.tenant_id == restaurant.tenant_id,
            Order.restaurant_id == restaurant.id,
            Order.business_date == business_date,
        )
    )
    return (current or 0) + 1


async def place_order_from_cart(
    session: AsyncSession,
    restaurant: Restaurant,
    conversation: Conversation,
    cart: Cart,
    *,
    actor: Actor = Actor.AI,
    now: datetime | None = None,
) -> Order:
    """Convert the cart into an order in one transaction. Idempotent per cart fingerprint."""
    if not hours.can_take_orders(restaurant, now):
        nxt = hours.next_opening(restaurant, now)
        raise RestaurantClosed(
            "We're not taking orders right now",
            next_opening=hours.format_time(nxt) if nxt else None,
        )
    quote = await cart_service.quote(session, restaurant, cart)
    if quote.is_empty:
        raise ValidationFailed("The cart is empty", code="CART_EMPTY")
    if quote.issues:
        raise ValidationFailed("The cart has problems to fix first", code="CART_INVALID", issues=quote.issues)
    if not quote.pickup_time_set:
        raise ValidationFailed("Pickup time is not set", code="PICKUP_TIME_REQUIRED")
    if quote.pickup_at is not None:
        problem = hours.validate_pickup_time(restaurant, quote.pickup_at, now)
        if problem:
            raise ValidationFailed(problem, code="INVALID_PICKUP_TIME")

    # Same cart generation + same contents = the same order (protects against double execution);
    # the generation bumps after each placed order so a repeat order later is a new order.
    idempotency_key = f"cart:{cart.id}:{cart.generation}:{quote.fingerprint()}"
    existing = await session.scalar(
        select(Order).where(Order.tenant_id == restaurant.tenant_id, Order.idempotency_key == idempotency_key)
    )
    if existing is not None:
        return existing

    local = hours.local_now(restaurant, now)
    business_date = local.date()
    order = Order(
        id=uuid.uuid4(),
        tenant_id=restaurant.tenant_id,
        restaurant_id=restaurant.id,
        customer_id=conversation.customer_id,
        conversation_id=conversation.id,
        order_number=await _next_order_number(session, restaurant, business_date),
        business_date=business_date,
        status=OrderStatus.PLACED,
        fulfillment_type="pickup",
        currency=quote.currency,
        subtotal_minor=quote.subtotal_minor,
        tax_minor=quote.tax_minor,
        fees_minor=quote.fees_minor,
        total_minor=quote.total_minor,
        payment_method=PaymentMethod.PAY_AT_PICKUP,
        requested_pickup_at=quote.pickup_at,
        pickup_eta=quote.pickup_at or (local + timedelta(minutes=restaurant.prep_time_minutes)),
        customer_name=quote.customer_name,
        notes=cart.notes,
        idempotency_key=idempotency_key,
    )
    order.items = [
        OrderItem(
            tenant_id=restaurant.tenant_id,
            menu_item_id=ln.item.id,
            position=i,
            name_snapshot=ln.item.name,
            unit_price_minor=ln.unit_price_minor,
            quantity=ln.quantity,
            options_snapshot=[
                {"group": o.group, "option": o.option, "price_delta_minor": o.price_delta_minor} for o in ln.options
            ],
            special_instructions=ln.special_instructions,
            line_total_minor=ln.line_total_minor,
        )
        for i, ln in enumerate(quote.lines)
    ]
    order.history = [
        OrderStatusHistory(tenant_id=restaurant.tenant_id, from_status=None, to_status=OrderStatus.PLACED, actor=actor)
    ]
    session.add(order)
    session.add(_event(order, "order.placed", conversation_id=str(conversation.id)))
    cart_service.clear(cart)
    cart.generation += 1
    await session.flush()
    # Exactly one fulfillment route, chosen now and never changed afterwards. Same
    # transaction as the order: an order can never exist without its POS job or receipt job.
    pos_route = await pos_orders.route_for(session, restaurant)
    if pos_route is not None:
        await pos_orders.enqueue_order(session, restaurant, order, pos_route, quote)
    else:
        await printing.enqueue_for_new_order(session, order)
    return order


async def get_order(
    session: AsyncSession, tenant_id: uuid.UUID, order_id: uuid.UUID, *, restaurant_id: uuid.UUID | None = None
) -> Order:
    query = (
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.history), selectinload(Order.customer))
        .where(Order.tenant_id == tenant_id, Order.id == order_id)
        .execution_options(populate_existing=True)
    )
    if restaurant_id is not None:
        query = query.where(Order.restaurant_id == restaurant_id)
    order = await session.scalar(query)
    if order is None:
        raise NotFoundError("Order not found", code="ORDER_NOT_FOUND")
    return order


async def find_customer_order(
    session: AsyncSession, conversation: Conversation, order_number: int | None = None
) -> Order | None:
    """The customer's order by number (most recent first), or their latest order."""
    query = (
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.history))
        .where(
            Order.tenant_id == conversation.tenant_id,
            Order.restaurant_id == conversation.restaurant_id,
            Order.customer_id == conversation.customer_id,
        )
        .order_by(Order.created_at.desc())
    )
    if order_number is not None:
        query = query.where(Order.order_number == order_number)
    return (await session.scalars(query.limit(1))).first()


async def transition(
    session: AsyncSession,
    order: Order,
    to_status: OrderStatus | str,
    *,
    actor: Actor,
    reason: str | None = None,
    eta_minutes: int | None = None,
    expected_version: int | None = None,
) -> Order:
    """The single path for every status change."""
    target = OrderStatus(to_status)
    if expected_version is not None and expected_version != order.version:
        raise ConcurrencyConflict(
            "The order was changed by someone else; refresh and try again",
            current_version=order.version,
            current_status=order.status,
        )
    if not can_transition(order.status, target, actor):
        raise InvalidTransition(
            f"Cannot move order from {order.status} to {target} as {actor}",
            current_status=order.status,
            allowed=[s.value for s in allowed_targets(order.status, actor)],
        )
    if eta_minutes is not None and not 0 < eta_minutes <= 240:
        raise ValidationFailed("eta_minutes must be between 1 and 240")
    from_status = order.status
    order.status = target
    order.status_reason = reason
    if eta_minutes is not None:
        order.pickup_eta = datetime.now(UTC) + timedelta(minutes=eta_minutes)
    try:
        # Order.version is the mapper's version_id_col: this UPDATE carries
        # "WHERE version = <loaded version>" and fails if someone else changed the order.
        await session.flush()
    except StaleDataError as exc:
        raise ConcurrencyConflict("The order was changed by someone else; refresh and try again") from exc
    session.add(
        OrderStatusHistory(
            tenant_id=order.tenant_id,
            order_id=order.id,
            from_status=from_status,
            to_status=target,
            actor=actor,
            reason=reason,
        )
    )
    session.add(_event(order, f"order.{target.value}", from_status=from_status, reason=reason, actor=str(actor)))
    await session.flush()
    return order


def order_status_view(order: Order, restaurant: Restaurant) -> dict[str, Any]:
    tz = hours.local_now(restaurant).tzinfo
    eta = order.pickup_eta.astimezone(tz) if order.pickup_eta else None
    status = OrderStatus(order.status)
    return {
        "order_number": order.order_number,
        "status": status.value,
        "status_meaning": STATUS_DESCRIPTIONS[status],
        "pickup_eta": hours.format_time(eta) if eta else None,
        "total": format_money(order.total_minor, order.currency),
        "items": [f"{i.quantity} x {i.name_snapshot}" for i in order.items],
        "can_cancel": can_transition(order.status, OrderStatus.CANCELLED, Actor.CUSTOMER),
        "placed_at": hours.format_time(order.created_at.astimezone(tz)) if order.created_at else None,
    }
