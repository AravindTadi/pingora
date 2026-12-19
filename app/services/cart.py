"""Cart management and pricing.

The cart stores only references (menu item ids, option ids, quantities). Every quote
recomputes prices and availability from the current menu, so the model can never
introduce a price, and a menu change is reflected before the order is placed.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Cart, Conversation, MenuItem, MenuItemOption, MenuItemOptionGroup, Restaurant
from app.services import catalog, hours, pos_orders
from app.services.errors import ItemUnavailable, NotFoundError, ValidationFailed
from app.services.money import format_money, tax_on

MAX_QUANTITY_PER_LINE = 50
MAX_LINES = 30


@dataclass
class PricedOption:
    group: str
    option: str
    option_id: uuid.UUID
    price_delta_minor: int


@dataclass
class PricedLine:
    line_id: str
    item: MenuItem
    quantity: int
    options: list[PricedOption]
    unit_price_minor: int
    line_total_minor: int
    special_instructions: str | None
    problem: str | None = None  # e.g. item became unavailable since it was added

    def describe(self) -> str:
        opts = ", ".join(o.option for o in self.options)
        text = f"{self.quantity} x {self.item.name}"
        if opts:
            text += f" ({opts})"
        if self.special_instructions:
            text += f" - note: {self.special_instructions}"
        return text


@dataclass
class CartQuote:
    currency: str
    lines: list[PricedLine]
    subtotal_minor: int
    tax_minor: int
    fees_minor: int
    total_minor: int
    tax_rate_bps: int
    pickup_at: datetime | None
    pickup_time_set: bool
    customer_name: str | None
    issues: list[str] = field(default_factory=list)
    # "rate" = restaurant.tax_rate_bps; "pos" = tax and total came from the restaurant's POS.
    tax_source: str = "rate"

    @property
    def is_empty(self) -> bool:
        return not self.lines

    @property
    def is_orderable(self) -> bool:
        return bool(self.lines) and not self.issues

    def fingerprint(self) -> str:
        """Stable hash of what the customer would be confirming."""
        canonical = {
            "lines": [
                [
                    ln.item.id.hex,
                    ln.quantity,
                    sorted(o.option_id.hex for o in ln.options),
                    ln.special_instructions or "",
                    ln.unit_price_minor,
                ]
                for ln in self.lines
            ],
            "total": self.total_minor,
            "pickup_at": int(self.pickup_at.timestamp()) if self.pickup_at else None,
            "name": self.customer_name or "",
        }
        return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()[:32]

    def money(self, amount_minor: int) -> str:
        return format_money(amount_minor, self.currency)

    def to_tool_result(self, restaurant: Restaurant) -> dict[str, Any]:
        pickup = (
            hours.format_time(self.pickup_at.astimezone(hours.local_now(restaurant).tzinfo))
            if self.pickup_at
            else ("ASAP" if self.pickup_time_set else None)
        )
        return {
            "lines": [
                {
                    "line_id": ln.line_id,
                    "item_code": ln.item.code,
                    "name": ln.item.name,
                    "quantity": ln.quantity,
                    "options": [o.option for o in ln.options],
                    "special_instructions": ln.special_instructions,
                    "unit_price": self.money(ln.unit_price_minor),
                    "line_total": self.money(ln.line_total_minor),
                    **({"problem": ln.problem} if ln.problem else {}),
                }
                for ln in self.lines
            ],
            "subtotal": self.money(self.subtotal_minor),
            "tax": self.money(self.tax_minor),
            "total": self.money(self.total_minor),
            "fulfillment": "pickup",
            "pickup_time": pickup,
            "customer_name": self.customer_name,
            "payment": "pay at pickup (counter)",
            "issues": self.issues,
            "ready_to_review": self.is_orderable and self.pickup_time_set and bool(self.customer_name),
        }

    def summary_text(self, restaurant: Restaurant) -> str:
        """Templated, engine-computed order summary shown before confirmation."""
        rows = [f"• {ln.describe()} - {self.money(ln.line_total_minor)}" for ln in self.lines]
        tz = hours.local_now(restaurant).tzinfo
        pickup = hours.format_time(self.pickup_at.astimezone(tz)) if self.pickup_at else "ASAP"
        tax_label = "Tax" if self.tax_source == "pos" else f"Tax ({self.tax_rate_bps / 100:g}%)"
        return "\n".join(
            [
                "*Your order*",
                *rows,
                "",
                f"Subtotal: {self.money(self.subtotal_minor)}",
                f"{tax_label}: {self.money(self.tax_minor)}",
                f"*Total: {self.money(self.total_minor)}*",
                f"Pickup: {pickup}" + (f" for {self.customer_name}" if self.customer_name else ""),
                "Payment: pay at the counter",
            ]
        )


# --- Cart persistence -------------------------------------------------------------------


async def get_cart(session: AsyncSession, conversation: Conversation) -> Cart | None:
    cart = await session.scalar(
        select(Cart).where(Cart.tenant_id == conversation.tenant_id, Cart.conversation_id == conversation.id)
    )
    if cart and cart.expires_at and cart.expires_at < datetime.now(UTC):
        cart.items = []
        cart.pickup_at = None
        cart.pickup_time_set = False
        cart.expires_at = None
    return cart


async def get_or_create_cart(session: AsyncSession, conversation: Conversation, ttl_hours: int = 3) -> Cart:
    cart = await get_cart(session, conversation)
    if cart is None:
        cart = Cart(
            id=uuid.uuid4(),
            generation=0,
            tenant_id=conversation.tenant_id,
            conversation_id=conversation.id,
            restaurant_id=conversation.restaurant_id,
            items=[],
        )
        session.add(cart)
    cart.expires_at = datetime.now(UTC) + timedelta(hours=ttl_hours)
    return cart


def _next_line_id(cart: Cart) -> str:
    numbers = [int(line["line_id"][1:]) for line in cart.items if str(line.get("line_id", "")).startswith("L")]
    return f"L{max(numbers, default=0) + 1}"


def _resolve_options(item: MenuItem, requested: list[str]) -> list[MenuItemOption]:
    """Match requested options by id or name and enforce group min/max rules.

    Required groups with a default option are filled automatically; required groups
    without a default raise OPTIONS_REQUIRED listing the choices so the AI can ask.
    """
    all_options: list[tuple[MenuItemOptionGroup, MenuItemOption]] = [
        (group, opt) for group in item.option_groups for opt in group.options
    ]
    chosen: list[tuple[MenuItemOptionGroup, MenuItemOption]] = []
    for raw in requested:
        ref = raw.strip().lower()
        match = next((p for p in all_options if str(p[1].id) == ref), None)
        if match is None:
            match = next((p for p in all_options if p[1].name.lower() == ref), None)
        if match is None:
            match = next((p for p in all_options if ref and ref in p[1].name.lower()), None)
        if match is None:
            raise ValidationFailed(
                f"{item.name} has no option {raw!r}",
                code="UNKNOWN_OPTION",
                item=item.name,
                valid_options={g.name: [o.name for o in g.options] for g in item.option_groups},
            )
        if not match[1].is_available:
            raise ItemUnavailable(f"{match[1].name} is not available right now", item=item.name, option=match[1].name)
        if match not in chosen:
            chosen.append(match)

    result: list[MenuItemOption] = []
    for group in item.option_groups:
        picked = [opt for g, opt in chosen if g.id == group.id]
        if not picked and group.min_select > 0:
            defaults = [o for o in group.options if o.is_default and o.is_available]
            if defaults:
                picked = defaults[: group.min_select]
        if len(picked) < group.min_select:
            raise ValidationFailed(
                f"Please choose {group.name.lower()} for {item.name}",
                code="OPTIONS_REQUIRED",
                item=item.name,
                group=group.name,
                min_select=group.min_select,
                max_select=group.max_select,
                choices=[o.name for o in group.options if o.is_available],
            )
        if len(picked) > group.max_select:
            raise ValidationFailed(
                f"{item.name}: choose at most {group.max_select} for {group.name}",
                code="TOO_MANY_OPTIONS",
                item=item.name,
                group=group.name,
            )
        result.extend(picked)
    return result


def _validate_quantity(quantity: int) -> None:
    if quantity < 1 or quantity > MAX_QUANTITY_PER_LINE:
        raise ValidationFailed(f"Quantity must be between 1 and {MAX_QUANTITY_PER_LINE}", code="INVALID_QUANTITY")


def _clean_note(note: str | None) -> str | None:
    note = (note or "").strip()
    return note[:280] or None


async def add_item(
    session: AsyncSession,
    restaurant: Restaurant,
    cart: Cart,
    *,
    item_ref: str,
    quantity: int = 1,
    options: list[str] | None = None,
    special_instructions: str | None = None,
) -> dict[str, Any]:
    _validate_quantity(quantity)
    if len(cart.items) >= MAX_LINES:
        raise ValidationFailed("The cart is full", code="CART_FULL")
    item = await catalog.get_item(session, restaurant, item_ref)
    if not item.is_available:
        alternatives = await catalog.search_menu(session, restaurant, category=item.category.name, limit=3)
        raise ItemUnavailable(
            f"{item.name} is sold out right now",
            item=item.name,
            alternatives=[h.item.name for h in alternatives if h.item.id != item.id],
        )
    resolved = _resolve_options(item, options or [])
    line = {
        "line_id": _next_line_id(cart),
        "menu_item_id": str(item.id),
        "quantity": quantity,
        "option_ids": [str(o.id) for o in resolved],
        "special_instructions": _clean_note(special_instructions),
    }
    cart.items = [*cart.items, line]  # reassign so SQLAlchemy sees the JSONB change
    return line


def _find_line(cart: Cart, line_id: str) -> dict[str, Any]:
    line = next((ln for ln in cart.items if ln["line_id"].lower() == line_id.strip().lower()), None)
    if line is None:
        raise NotFoundError(
            f"No cart line {line_id!r}", code="LINE_NOT_FOUND", line_ids=[ln["line_id"] for ln in cart.items]
        )
    return line


async def update_line(
    session: AsyncSession,
    restaurant: Restaurant,
    cart: Cart,
    *,
    line_id: str,
    quantity: int | None = None,
    options: list[str] | None = None,
    special_instructions: str | None = None,
) -> dict[str, Any]:
    line = dict(_find_line(cart, line_id))
    if quantity is not None:
        _validate_quantity(quantity)
        line["quantity"] = quantity
    if options is not None:
        item = await catalog.get_item(session, restaurant, line["menu_item_id"])
        line["option_ids"] = [str(o.id) for o in _resolve_options(item, options)]
    if special_instructions is not None:
        line["special_instructions"] = _clean_note(special_instructions)
    cart.items = [line if ln["line_id"] == line["line_id"] else ln for ln in cart.items]
    return line


def remove_line(cart: Cart, line_id: str) -> None:
    line = _find_line(cart, line_id)
    cart.items = [ln for ln in cart.items if ln["line_id"] != line["line_id"]]


def clear(cart: Cart) -> None:
    cart.items = []
    cart.pickup_at = None
    cart.pickup_time_set = False


def set_pickup(
    restaurant: Restaurant,
    cart: Cart,
    *,
    pickup_time: str | None,
    customer_name: str | None = None,
    now: datetime | None = None,
) -> None:
    """pickup_time: "asap" / None for as soon as possible, or a time like "19:30" / "7:30 pm"."""
    if pickup_time is None or pickup_time.strip().lower() in {"asap", "now", "as soon as possible", ""}:
        cart.pickup_at = None
    else:
        try:
            requested = hours.parse_local_time(restaurant, pickup_time, now)
        except ValueError as exc:
            raise ValidationFailed(str(exc), code="INVALID_TIME") from exc
        problem = hours.validate_pickup_time(restaurant, requested, now)
        if problem:
            raise ValidationFailed(
                problem,
                code="INVALID_PICKUP_TIME",
                earliest=hours.format_time(hours.earliest_pickup(restaurant, now)),
            )
        cart.pickup_at = requested
    cart.pickup_time_set = True
    if customer_name:
        cart.customer_name = customer_name.strip()[:200]


async def quote(session: AsyncSession, restaurant: Restaurant, cart: Cart | None) -> CartQuote:
    """Price the cart from the live menu. Problems are reported, never silently dropped."""
    lines_data = cart.items if cart else []
    item_ids = [uuid.UUID(ln["menu_item_id"]) for ln in lines_data]
    items = await catalog.get_items_by_ids(session, restaurant, item_ids)
    priced: list[PricedLine] = []
    issues: list[str] = []
    for ln in lines_data:
        item = items.get(uuid.UUID(ln["menu_item_id"]))
        if item is None:
            issues.append(f"Line {ln['line_id']} refers to an item that is no longer on the menu")
            continue
        option_index = {str(o.id): (g, o) for g in item.option_groups for o in g.options}
        opts: list[PricedOption] = []
        problem = None if item.is_available else f"{item.name} is sold out"
        for oid in ln.get("option_ids", []):
            pair = option_index.get(oid)
            if pair is None:
                problem = problem or f"An option on {item.name} is no longer offered"
                continue
            group, opt = pair
            if not opt.is_available:
                problem = problem or f"{opt.name} is no longer available"
            opts.append(PricedOption(group.name, opt.name, opt.id, opt.price_delta_minor))
        unit = item.price_minor + sum(o.price_delta_minor for o in opts)
        line = PricedLine(
            line_id=ln["line_id"],
            item=item,
            quantity=int(ln["quantity"]),
            options=opts,
            unit_price_minor=unit,
            line_total_minor=unit * int(ln["quantity"]),
            special_instructions=ln.get("special_instructions"),
            problem=problem,
        )
        if problem:
            issues.append(f"Line {line.line_id}: {problem}")
        priced.append(line)
    subtotal = sum(ln.line_total_minor for ln in priced)
    tax = tax_on(subtotal, restaurant.tax_rate_bps)
    fees = 0
    result = CartQuote(
        currency=restaurant.currency,
        lines=priced,
        subtotal_minor=subtotal,
        tax_minor=tax,
        fees_minor=fees,
        total_minor=subtotal + tax + fees,
        tax_rate_bps=restaurant.tax_rate_bps,
        pickup_at=cart.pickup_at if cart else None,
        pickup_time_set=bool(cart and cart.pickup_time_set),
        customer_name=cart.customer_name if cart else None,
        issues=issues,
    )
    # A restaurant whose orders go to its POS: every line must exist there, and the POS's
    # own tax and total replace ours when quoting is on. A no-op for everyone else.
    await pos_orders.apply_to_quote(session, restaurant, result)
    return result
