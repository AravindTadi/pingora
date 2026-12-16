"""Tools the model can call, and the executor that runs them against the ordering core.

The executor injects tenant, restaurant, customer and conversation from the session. The
model never supplies those ids, so a prompt injection cannot reach another tenant's data.
Arguments are validated with Pydantic before anything runs.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.logging_config import get_logger
from app.models import Actor, Cart, Conversation, Customer, Order, OrderStatus, Restaurant
from app.services import cart as cart_service
from app.services import catalog, hours, orders
from app.services.cart import CartQuote
from app.services.conversations import PENDING_AT_KEY, PENDING_KEY
from app.services.errors import ConfirmationRequired, DomainError
from app.services.money import format_money
from app.services.order_state import CUSTOMER_CANCELLABLE

log = get_logger(__name__)

CONFIRM_BUTTON_ID = "confirm_order"
EDIT_BUTTON_ID = "edit_order"

# A typed confirmation must be nothing but a yes: "yes please" confirms, "yes but no fries"
# does not, so a change request can never ride along with a confirmation. "Confirm order" is
# the Confirm button's title: on a text-only channel the customer types it instead of tapping.
_AFFIRMATIVE = re.compile(
    r"\b(yes|yeah|yep|yup|y|sure|ok|okay|confirm(ed)?( (the |my )?order)?|correct|looks good|sounds good|perfect|"
    r"place (it|the order|my order)|go ahead|do it|that'?s (right|it|correct|all)|great)\b",
    re.IGNORECASE,
)
_FILLER = re.compile(r"\b(please|pls|thanks|thank you|thx|ty|to me|and|it|all|good)\b", re.IGNORECASE)


def is_confirmation(text: str) -> bool:
    """True when every line of the customer's turn is a Confirm tap or a plain yes."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    confirmed = False
    for line in lines:
        if line.startswith(f"[button:{CONFIRM_BUTTON_ID}]"):
            confirmed = True
            continue
        rest, hits = _AFFIRMATIVE.subn(" ", line)
        if re.search(r"\w", _FILLER.sub(" ", rest)):
            return False  # something other than a yes: a question, a change, a no
        confirmed = confirmed or hits > 0
    return confirmed


# --- Argument schemas ---------------------------------------------------------------------


class NoArgs(BaseModel):
    pass


class GetMenuArgs(BaseModel):
    category: str | None = Field(None, description="Only this category, e.g. 'Burgers'. Omit for all.")


class SearchMenuArgs(BaseModel):
    query: str | None = Field(None, description="Words to match in names and descriptions, e.g. 'spicy chicken'.")
    tags: list[str] | None = Field(None, description="Required dietary tags, e.g. ['vegetarian'].")
    max_price: float | None = Field(None, description="Maximum base price in dollars.", ge=0)
    category: str | None = None


class ItemRefArgs(BaseModel):
    item: str = Field(..., description="Item code from the menu index (e.g. 'B02') or exact item name.")


class AddToCartArgs(BaseModel):
    item: str = Field(..., description="Item code (preferred) or exact name.")
    quantity: int = Field(1, ge=1, le=50)
    options: list[str] = Field(
        default_factory=list, description="Option names or option_ids, e.g. ['Medium', 'Fries']."
    )
    special_instructions: str | None = Field(None, max_length=280)


class UpdateCartItemArgs(BaseModel):
    line_id: str = Field(..., description="Cart line id such as 'L2' from get_cart.")
    quantity: int | None = Field(None, ge=1, le=50)
    options: list[str] | None = Field(None, description="Replaces all options on the line when given.")
    special_instructions: str | None = Field(None, max_length=280)


class RemoveFromCartArgs(BaseModel):
    line_id: str


class SetPickupArgs(BaseModel):
    pickup_time: str = Field(..., description="'asap' or a local time today such as '18:30' or '6:30 pm'.")
    customer_name: str | None = Field(None, description="Name for the order, as the customer gave it.")


class OrderRefArgs(BaseModel):
    order_number: int | None = Field(None, description="Order number; omit for the customer's latest order.")


class CancelOrderArgs(OrderRefArgs):
    reason: str | None = Field(None, max_length=280)


class HandoffArgs(BaseModel):
    reason: str = Field(..., max_length=500, description="Short summary for the staff member.")


# --- Execution context ----------------------------------------------------------------------


@dataclass
class TurnEffects:
    """Side effects of a turn that the renderer needs to know about."""

    review_quote: CartQuote | None = None
    placed_order: Order | None = None
    cancelled_order: Order | None = None
    handoff_reason: str | None = None
    cart_changed: bool = False  # items or pickup details changed during this turn
    tool_results: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ToolContext:
    session: AsyncSession
    restaurant: Restaurant
    conversation: Conversation
    customer: Customer
    inbound_text: str
    cart_ttl_hours: int = 3
    confirmation_ttl_minutes: int = 15
    now: datetime | None = None
    effects: TurnEffects = field(default_factory=TurnEffects)
    _cart: Cart | None = None

    async def cart(self) -> Cart:
        if self._cart is None:
            self._cart = await cart_service.get_or_create_cart(self.session, self.conversation, self.cart_ttl_hours)
        return self._cart

    async def quote(self) -> CartQuote:
        return await cart_service.quote(self.session, self.restaurant, await self.cart())

    def customer_confirmed(self) -> bool:
        return is_confirmation(self.inbound_text)

    def clock(self) -> datetime:
        return self.now or datetime.now(UTC)

    def cart_changed(self) -> None:
        self.effects.cart_changed = True
        self.effects.review_quote = None  # a summary prepared earlier this turn is now stale

    def clear_pending_confirmation(self) -> None:
        self.conversation.state = {
            k: v for k, v in (self.conversation.state or {}).items() if k not in (PENDING_KEY, PENDING_AT_KEY)
        }


Handler = Callable[[ToolContext, Any], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args: type[BaseModel]
    handler: Handler

    def definition(self) -> dict[str, Any]:
        schema = self.args.model_json_schema()
        schema.pop("title", None)
        for prop in schema.get("properties", {}).values():
            prop.pop("title", None)
        schema.setdefault("properties", {})
        return {"name": self.name, "description": self.description, "input_schema": schema}


# --- Handlers -----------------------------------------------------------------------------


async def _get_restaurant_info(ctx: ToolContext, _: NoArgs) -> dict[str, Any]:
    r = ctx.restaurant
    window = hours.current_window(r, ctx.now)
    nxt = hours.next_opening(r, ctx.now)
    return {
        "name": r.name,
        "address": ", ".join(p for p in [r.address_line1, r.city, r.state, r.postal_code] if p),
        "phone": r.phone,
        "open_now": window is not None,
        "accepting_orders": hours.can_take_orders(r, ctx.now),
        "closes_at": hours.format_time(window.closes) if window else None,
        "next_opening": nxt.strftime("%A %I:%M %p") if nxt and not window else None,
        "hours": hours.format_hours(r.hours),
        "order_modes": ["pickup"],
        "payment": "Pay at the counter on pickup (cash or card).",
        "prep_time_minutes": r.prep_time_minutes,
        "policies": (r.settings or {}).get("policies", []),
    }


async def _get_menu(ctx: ToolContext, args: GetMenuArgs) -> dict[str, Any]:
    menus = await catalog.get_menu_tree(ctx.session, ctx.restaurant)
    categories = []
    for menu in menus:
        for cat in menu.categories:
            if args.category and args.category.lower() not in cat.name.lower():
                continue
            items = [catalog.item_summary(i) for i in cat.items if not i.is_archived]
            if items:
                categories.append({"category": cat.name, "items": items})
    if not categories:
        return {"error": "CATEGORY_NOT_FOUND", "categories": [c.name for m in menus for c in m.categories]}
    return {"categories": categories}


async def _search_menu(ctx: ToolContext, args: SearchMenuArgs) -> dict[str, Any]:
    hits = await catalog.search_menu(
        ctx.session,
        ctx.restaurant,
        query=args.query,
        tags=args.tags,
        max_price_minor=round(args.max_price * 100) if args.max_price is not None else None,
        category=args.category,
    )
    return {"results": [catalog.item_summary(h.item) for h in hits], "count": len(hits)}


async def _get_item_details(ctx: ToolContext, args: ItemRefArgs) -> dict[str, Any]:
    item = await catalog.get_item(ctx.session, ctx.restaurant, args.item)
    return catalog.item_details(item)


async def _get_cart(ctx: ToolContext, _: NoArgs) -> dict[str, Any]:
    return (await ctx.quote()).to_tool_result(ctx.restaurant)


async def _add_to_cart(ctx: ToolContext, args: AddToCartArgs) -> dict[str, Any]:
    cart = await ctx.cart()
    line = await cart_service.add_item(
        ctx.session,
        ctx.restaurant,
        cart,
        item_ref=args.item,
        quantity=args.quantity,
        options=args.options,
        special_instructions=args.special_instructions,
    )
    ctx.cart_changed()
    return {"added_line_id": line["line_id"], "cart": (await ctx.quote()).to_tool_result(ctx.restaurant)}


async def _update_cart_item(ctx: ToolContext, args: UpdateCartItemArgs) -> dict[str, Any]:
    cart = await ctx.cart()
    await cart_service.update_line(
        ctx.session,
        ctx.restaurant,
        cart,
        line_id=args.line_id,
        quantity=args.quantity,
        options=args.options,
        special_instructions=args.special_instructions,
    )
    ctx.cart_changed()
    return {"updated": args.line_id, "cart": (await ctx.quote()).to_tool_result(ctx.restaurant)}


async def _remove_from_cart(ctx: ToolContext, args: RemoveFromCartArgs) -> dict[str, Any]:
    cart_service.remove_line(await ctx.cart(), args.line_id)
    ctx.cart_changed()
    return {"removed": args.line_id, "cart": (await ctx.quote()).to_tool_result(ctx.restaurant)}


async def _clear_cart(ctx: ToolContext, _: NoArgs) -> dict[str, Any]:
    cart_service.clear(await ctx.cart())
    ctx.clear_pending_confirmation()
    ctx.cart_changed()
    return {"status": "cart_cleared", "note": "Nothing was ordered. The customer can start again any time."}


async def _set_pickup_details(ctx: ToolContext, args: SetPickupArgs) -> dict[str, Any]:
    cart = await ctx.cart()
    name = args.customer_name
    cart_service.set_pickup(ctx.restaurant, cart, pickup_time=args.pickup_time, customer_name=name, now=ctx.now)
    if name and not ctx.customer.name:
        ctx.customer.name = name.strip()[:200]
    if not cart.customer_name and ctx.customer.name:
        cart.customer_name = ctx.customer.name
    ctx.cart_changed()
    return {"cart": (await ctx.quote()).to_tool_result(ctx.restaurant)}


async def _review_order(ctx: ToolContext, _: NoArgs) -> dict[str, Any]:
    cart = await ctx.cart()
    if not cart.customer_name and ctx.customer.name:
        # The model is not shown the name on file, so the order picks it up here.
        cart.customer_name = ctx.customer.name
    quote = await ctx.quote()
    missing = []
    if quote.is_empty:
        missing.append("items")
    if not quote.pickup_time_set:
        missing.append("pickup time")
    if not quote.customer_name:
        missing.append("name for the order")
    if missing or quote.issues:
        return {"error": "NOT_READY", "missing": missing, "issues": quote.issues}
    if not hours.can_take_orders(ctx.restaurant, ctx.now):
        return {"error": "RESTAURANT_CLOSED", "message": "We're not taking orders right now."}
    # The summary can be confirmed only once it has been sent (mark_summary_sent). One
    # that shows exactly what the customer was already sent stays confirmable.
    fingerprint = quote.fingerprint()
    state = dict(ctx.conversation.state or {})
    if state.get(PENDING_KEY) != fingerprint:
        state.pop(PENDING_AT_KEY, None)
    ctx.conversation.state = {**state, PENDING_KEY: fingerprint}
    ctx.effects.review_quote = quote
    return {
        "status": "summary_will_be_shown_with_confirm_buttons",
        "total": quote.money(quote.total_minor),
        "note": "Do not repeat the items or prices; the system shows the itemized summary.",
    }


async def auto_review(ctx: ToolContext) -> bool:
    """Show the summary without waiting for the model to ask for it.

    Called at the end of a turn that changed the cart: if the order is now complete (items,
    pickup time, name, restaurant open) the customer gets the itemized summary with Confirm
    and Edit buttons. Returns False, changing nothing, when the order is not ready yet.
    """
    if ctx.effects.review_quote is not None or ctx.effects.placed_order is not None:
        return False
    if not ctx.effects.cart_changed or ctx.effects.handoff_reason:
        return False
    return "error" not in await _review_order(ctx, NoArgs())


async def _place_order(ctx: ToolContext, _: NoArgs) -> dict[str, Any]:
    quote = await ctx.quote()
    state = ctx.conversation.state or {}
    pending = state.get(PENDING_KEY)
    shown_at = state.get(PENDING_AT_KEY)
    if not shown_at or pending != quote.fingerprint():
        problem = "The customer has not been shown this exact order."
    elif ctx.clock() - datetime.fromisoformat(shown_at) > timedelta(minutes=ctx.confirmation_ttl_minutes):
        problem = "The summary was shown too long ago."
    elif not ctx.customer_confirmed():
        problem = "The customer's latest message is not a plain confirmation."
    else:
        problem = None
    if problem:
        # Do not rely on the model to recover: show the current summary ourselves, so every
        # rejected attempt ends with the customer looking at the order and a Confirm button.
        ctx.clear_pending_confirmation()
        review = await _review_order(ctx, NoArgs())
        if "error" in review:
            return review
        raise ConfirmationRequired(
            f"{problem} Nothing was ordered. The system is now showing the summary with Confirm and "
            "Edit buttons; reply with one short line asking the customer to confirm.",
        )
    order = await orders.place_order_from_cart(
        ctx.session, ctx.restaurant, ctx.conversation, await ctx.cart(), actor=Actor.AI, now=ctx.now
    )
    ctx.clear_pending_confirmation()
    ctx.effects.placed_order = order
    return {
        "order_number": order.order_number,
        "status": order.status,
        "total": format_money(order.total_minor, order.currency),
        "pickup_eta": hours.format_time(order.pickup_eta.astimezone(hours.local_now(ctx.restaurant).tzinfo))
        if order.pickup_eta
        else None,
        "payment": "pay at the counter",
        "next": "The restaurant will confirm shortly; the customer gets a WhatsApp update.",
    }


async def _get_order_status(ctx: ToolContext, args: OrderRefArgs) -> dict[str, Any]:
    order = await orders.find_customer_order(ctx.session, ctx.conversation, args.order_number)
    if order is None:
        return {"error": "ORDER_NOT_FOUND", "message": "No matching order for this customer."}
    return orders.order_status_view(order, ctx.restaurant)


async def _cancel_order(ctx: ToolContext, args: CancelOrderArgs) -> dict[str, Any]:
    order = await orders.find_customer_order(ctx.session, ctx.conversation, args.order_number)
    if order is None:
        return {
            "error": "ORDER_NOT_FOUND",
            "message": "No order has been placed. If the customer wants to drop the items in their "
            "cart, call clear_cart instead.",
        }
    if OrderStatus(order.status) not in CUSTOMER_CANCELLABLE:
        return {
            "error": "CANNOT_CANCEL",
            "status": order.status,
            "message": "The kitchen has already started this order; staff must handle changes.",
        }
    await orders.transition(
        ctx.session, order, OrderStatus.CANCELLED, actor=Actor.CUSTOMER, reason=args.reason or "customer request"
    )
    ctx.effects.cancelled_order = order
    return {"order_number": order.order_number, "status": order.status}


async def _handoff_to_staff(ctx: ToolContext, args: HandoffArgs) -> dict[str, Any]:
    ctx.conversation.needs_human = True
    ctx.conversation.ai_paused = True
    ctx.conversation.handoff_reason = args.reason
    ctx.effects.handoff_reason = args.reason
    return {"status": "handed_off", "message": "A team member will reply in this chat."}


TOOLS: list[Tool] = [
    Tool(
        "get_restaurant_info",
        "Opening hours, whether ordering is open now, address, phone, payment and policies.",
        NoArgs,
        _get_restaurant_info,
    ),
    Tool(
        "get_menu",
        "List menu items by category with prices (menu lookup). Use for 'what do you have' questions.",
        GetMenuArgs,
        _get_menu,
    ),
    Tool(
        "search_menu",
        "Find menu items by keywords, dietary tags (vegetarian, vegan, gluten-free, spicy) or max price.",
        SearchMenuArgs,
        _search_menu,
    ),
    Tool(
        "get_item_details",
        "Full description, allergens, calories and option groups (with option ids) for one item.",
        ItemRefArgs,
        _get_item_details,
    ),
    Tool(
        "get_cart", "Current cart lines with line ids and system-computed subtotal, tax and total.", NoArgs, _get_cart
    ),
    Tool(
        "add_to_cart",
        "Add an item to the cart with quantity, options and an optional kitchen note.",
        AddToCartArgs,
        _add_to_cart,
    ),
    Tool(
        "update_cart_item",
        "Change quantity, options or the note on an existing cart line.",
        UpdateCartItemArgs,
        _update_cart_item,
    ),
    Tool("remove_from_cart", "Remove a line from the cart.", RemoveFromCartArgs, _remove_from_cart),
    Tool(
        "clear_cart",
        "Empty the cart and void the pending summary. Use when the customer declines the order "
        "or wants to start over before it was placed.",
        NoArgs,
        _clear_cart,
    ),
    Tool(
        "set_pickup_details",
        "Set pickup time (ASAP or a time today) and the name for the order.",
        SetPickupArgs,
        _set_pickup_details,
    ),
    Tool(
        "review_order",
        "Show the customer the final itemized summary with Confirm/Edit buttons. "
        "Call when the cart, pickup time and name are complete.",
        NoArgs,
        _review_order,
    ),
    Tool(
        "place_order",
        "Place the order. Only after the customer confirmed the summary from review_order in their latest message.",
        NoArgs,
        _place_order,
    ),
    Tool(
        "get_order_status",
        "Status and pickup ETA of the customer's latest order or a given order number.",
        OrderRefArgs,
        _get_order_status,
    ),
    Tool(
        "cancel_order",
        "Cancel the customer's order if the kitchen has not started preparing it.",
        CancelOrderArgs,
        _cancel_order,
    ),
    Tool(
        "handoff_to_staff",
        "Hand the conversation to a human (complaints, allergy guarantees, payment issues, "
        "anything unusual). Pauses the assistant.",
        HandoffArgs,
        _handoff_to_staff,
    ),
]

TOOLS_BY_NAME = {t.name: t for t in TOOLS}


def tool_definitions() -> list[dict[str, Any]]:
    return [t.definition() for t in TOOLS]


@dataclass
class ToolOutcome:
    tool_use_id: str
    name: str
    result: dict[str, Any]
    is_error: bool

    def to_block(self) -> dict[str, Any]:
        block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": self.tool_use_id,
            "content": json.dumps(self.result, default=str),
        }
        if self.is_error:
            block["is_error"] = True
        return block


async def execute_tool(ctx: ToolContext, tool_use: dict[str, Any]) -> ToolOutcome:
    name = tool_use.get("name", "")
    tool_id = tool_use.get("id", "")
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        return ToolOutcome(tool_id, name, {"error": "UNKNOWN_TOOL", "tool": name}, True)
    try:
        args = tool.args.model_validate(tool_use.get("input") or {})
    except ValidationError as exc:
        return ToolOutcome(
            tool_id, name, {"error": "INVALID_ARGUMENTS", "details": exc.errors(include_url=False)}, True
        )
    try:
        # Domain services validate before they mutate, so a DomainError leaves state untouched.
        # Any other exception (database errors included) propagates and fails the whole turn,
        # which rolls the transaction back; the worker then sends a polite fallback reply.
        result = await tool.handler(ctx, args)
    except DomainError as exc:
        log.info("tool.domain_error", tool=name, code=exc.code)
        return ToolOutcome(tool_id, name, exc.to_dict(), True)
    is_error = isinstance(result, dict) and "error" in result
    ctx.effects.tool_results.append({"tool": name, "result": result})
    return ToolOutcome(tool_id, name, result, is_error)
