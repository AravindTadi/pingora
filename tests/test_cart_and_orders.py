"""Cart pricing, order placement, the state machine with the database, and tenant isolation."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker, set_tenant
from app.models import Actor, Conversation, MenuItem, OrderStatus, OutboxEvent, Restaurant
from app.services import cart as cart_service
from app.services import orders
from app.services.errors import ConcurrencyConflict, InvalidTransition, ItemUnavailable, ValidationFailed
from tests.conftest import OPEN_NOW


async def _cart_with_burger(session: AsyncSession, restaurant: Restaurant, conversation: Conversation):  # type: ignore[no-untyped-def]
    cart = await cart_service.get_or_create_cart(session, conversation)
    await cart_service.add_item(
        session, restaurant, cart, item_ref="B02", quantity=2, options=["Medium Rare", "Onion Rings", "Bacon"]
    )
    await cart_service.add_item(session, restaurant, cart, item_ref="R02", options=["Unsweet"])
    return cart


async def test_quote_prices_from_menu(
    session: AsyncSession, restaurant: Restaurant, conversation: Conversation
) -> None:
    cart = await _cart_with_burger(session, restaurant, conversation)
    quote = await cart_service.quote(session, restaurant, cart)
    burger, tea = quote.lines
    # 15.99 + onion rings 2.00 + bacon 2.50 = 20.49 each
    assert burger.unit_price_minor == 2049
    assert burger.line_total_minor == 4098
    # Iced tea: drink size "Regular" filled in automatically as the default
    assert [o.option for o in tea.options] == ["Unsweet", "Regular"]
    assert quote.subtotal_minor == 4098 + 299
    assert quote.tax_minor == (4397 * 825 + 5000) // 10000
    assert quote.total_minor == quote.subtotal_minor + quote.tax_minor


async def test_required_option_without_default_asks(
    session: AsyncSession, restaurant: Restaurant, conversation: Conversation
) -> None:
    cart = await cart_service.get_or_create_cart(session, conversation)
    with pytest.raises(ValidationFailed) as exc:
        await cart_service.add_item(session, restaurant, cart, item_ref="M01")  # ribeye needs 2 sides
    assert exc.value.code == "OPTIONS_REQUIRED"
    assert "Mac & Cheese" in exc.value.details["choices"]


async def test_sold_out_item_suggests_alternatives(
    session: AsyncSession, restaurant: Restaurant, conversation: Conversation
) -> None:
    item = await session.scalar(select(MenuItem).where(MenuItem.restaurant_id == restaurant.id, MenuItem.code == "A03"))
    item.is_available = False
    await session.flush()
    cart = await cart_service.get_or_create_cart(session, conversation)
    with pytest.raises(ItemUnavailable) as exc:
        await cart_service.add_item(session, restaurant, cart, item_ref="A03")
    assert exc.value.details["alternatives"]


async def test_place_order_and_lifecycle(
    session: AsyncSession, restaurant: Restaurant, conversation: Conversation
) -> None:
    cart = await _cart_with_burger(session, restaurant, conversation)
    cart_service.set_pickup(restaurant, cart, pickup_time="7:00 pm", customer_name="Jordan", now=OPEN_NOW)
    order = await orders.place_order_from_cart(session, restaurant, conversation, cart, now=OPEN_NOW)

    assert order.status == OrderStatus.PLACED
    assert order.order_number >= 1
    assert [i.name_snapshot for i in order.items] == ["Bacon BBQ Burger", "Fresh Brewed Iced Tea"]
    assert cart.items == []  # cart cleared after placing

    events = list(await session.scalars(select(OutboxEvent).where(OutboxEvent.aggregate_id == order.id)))
    assert [e.event_type for e in events] == ["order.placed"]

    loaded = await orders.get_order(session, restaurant.tenant_id, order.id)
    await orders.transition(
        session, loaded, "confirmed", actor=Actor.STAFF, eta_minutes=25, expected_version=loaded.version
    )
    with pytest.raises(InvalidTransition):
        await orders.transition(session, loaded, "completed", actor=Actor.STAFF)
    with pytest.raises(ConcurrencyConflict):
        await orders.transition(session, loaded, "ready", actor=Actor.STAFF, expected_version=loaded.version - 1)
    await orders.transition(session, loaded, "ready", actor=Actor.STAFF)
    await orders.transition(session, loaded, "completed", actor=Actor.STAFF)
    assert [h.to_status for h in (await orders.get_order(session, restaurant.tenant_id, order.id)).history] == [
        "placed",
        "confirmed",
        "ready",
        "completed",
    ]


async def test_order_numbers_increment(
    session: AsyncSession, restaurant: Restaurant, conversation: Conversation
) -> None:
    numbers = []
    for _ in range(2):
        cart = await cart_service.get_or_create_cart(session, conversation)
        await cart_service.add_item(session, restaurant, cart, item_ref="D01")
        cart_service.set_pickup(restaurant, cart, pickup_time="asap", customer_name="Jordan", now=OPEN_NOW)
        numbers.append(
            (await orders.place_order_from_cart(session, restaurant, conversation, cart, now=OPEN_NOW)).order_number
        )
    assert numbers[1] == numbers[0] + 1


async def test_placing_is_idempotent(session: AsyncSession, restaurant: Restaurant, conversation: Conversation) -> None:
    cart = await cart_service.get_or_create_cart(session, conversation)
    await cart_service.add_item(session, restaurant, cart, item_ref="T02")
    cart_service.set_pickup(restaurant, cart, pickup_time="asap", customer_name="Jordan", now=OPEN_NOW)
    snapshot = list(cart.items)
    first = await orders.place_order_from_cart(session, restaurant, conversation, cart, now=OPEN_NOW)
    # Simulate the same placement executing twice (e.g. a retried job before the cart was cleared).
    cart.items = snapshot
    cart.pickup_time_set = True
    cart.generation -= 1
    second = await orders.place_order_from_cart(session, restaurant, conversation, cart, now=OPEN_NOW)
    assert first.id == second.id


async def test_row_level_security_hides_other_tenants(engine_ready: None, restaurant: Restaurant) -> None:
    async with get_sessionmaker()() as s:
        # No tenant set: RLS returns nothing even without a WHERE clause.
        assert (await s.execute(text("SELECT count(*) FROM menu_item"))).scalar_one() == 0
    async with get_sessionmaker()() as s:
        await set_tenant(s, uuid.uuid4())
        assert (await s.execute(text("SELECT count(*) FROM menu_item"))).scalar_one() == 0
    async with get_sessionmaker()() as s:
        await set_tenant(s, restaurant.tenant_id)
        assert (await s.execute(text("SELECT count(*) FROM menu_item"))).scalar_one() >= 37
