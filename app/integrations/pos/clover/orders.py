"""Clover order payloads and answers. Pure functions: no I/O.

Request (atomic checkout and atomic create take the same ``orderCart``):

    {"orderCart": {"orderType": {"id": ...}, "title": ..., "note": ...,
                   "lineItems": [{"item": {"id": ...}, "note": ...,
                                  "modifications": [{"modifier": {"id": ...}}]}]}}

Only ids, notes and the title are sent. Names, prices, taxes, ``printed`` and payment
fields are Clover's to fill in from the merchant's own inventory; nothing the model or the
customer typed can set a price. The atomic schema has no quantity field (``unitQty`` is for
items sold by weight), so each unit is its own line item.

Sources: https://docs.clover.com/dev/docs/create-an-atomic-order and the references
order.CheckoutAtomicOrder, order.CreateAtomicOrder, order.GetOrder. Clover's two tutorial
examples disagree on where a modifier's id goes; this follows the reference schema
(``modifications[].modifier.id``). Confirm it in the sandbox (contract test C07).
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from app.integrations.pos.clover.client import elements
from app.integrations.pos.types import (
    Execution,
    ExternalLine,
    ExternalOrder,
    PosError,
    PosOrderRequest,
    PrintRequest,
    ProviderQuote,
)

MAX_LINE_ITEMS = 3000  # Clover's documented limit for one order
MAX_NOTE = 255


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def clean_text(value: str | None, limit: int = MAX_NOTE) -> str | None:
    """Free text bound for a kitchen ticket: one line, printable, bounded."""
    if not value:
        return None
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    return text[:limit] or None


def build_order_cart(request: PosOrderRequest) -> dict[str, Any]:
    if not request.lines:
        raise PosError("EMPTY_ORDER", "An order needs at least one item")
    if len(request.lines) > MAX_LINE_ITEMS:
        raise PosError("TOO_MANY_LINE_ITEMS", f"An order is limited to {MAX_LINE_ITEMS} line items")
    line_items: list[dict[str, Any]] = []
    for line in request.lines:
        row: dict[str, Any] = {"item": {"id": line.item_id}}
        note = clean_text(line.note)
        if note:
            row["note"] = note
        if line.modifier_ids:
            row["modifications"] = [{"modifier": {"id": modifier_id}} for modifier_id in line.modifier_ids]
        line_items.append(row)
    cart: dict[str, Any] = {
        "orderType": {"id": request.order_type_id},
        "title": request.title,
        "lineItems": line_items,
    }
    note = clean_text(request.note)
    if note:
        cart["note"] = note
    return {"orderCart": cart}


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def parse_quote(body: Any) -> ProviderQuote:
    """The total Clover calculated for a cart.

    Clover says the checkout answer carries "the order total, and taxes" but its published
    example does not show the field. ``total`` is accepted at the top level or inside
    ``orderCart``; anything else means the quote is unusable, and the caller fails closed
    instead of guessing a price.
    """
    if not isinstance(body, dict):
        raise PosError("QUOTE_UNAVAILABLE", "Clover's quote could not be read")
    cart = _obj(body.get("orderCart"))
    total = _int(body.get("total"))
    if total is None:
        total = _int(cart.get("total"))
    if total is None or total < 0:
        raise PosError("QUOTE_UNAVAILABLE", "Clover's quote has no total")
    # The priced lines, when the answer has them, tell stale mirrored prices from tax.
    lines = elements(cart.get("lineItems"))
    if not lines:
        return ProviderQuote(total_minor=total, subtotal_minor=None)
    subtotal = 0
    for line in lines:
        price = _int(line.get("price"))
        amounts = [_int(m.get("amount")) for m in elements(line.get("modifications"))]
        if price is None or any(a is None for a in amounts):
            return ProviderQuote(total_minor=total, subtotal_minor=None)
        subtotal += price + sum(a for a in amounts if a is not None)
    return ProviderQuote(total_minor=total, subtotal_minor=subtotal)


def _line(raw: dict[str, Any]) -> ExternalLine:
    item = _obj(raw.get("item"))
    modifier_ids: list[str] | None = None
    if "modifications" in raw:
        modifier_ids = []
        for modification in elements(raw.get("modifications")):
            modifier = _obj(modification.get("modifier"))
            modifier_id = _str(modifier.get("id"))
            if modifier_id:
                modifier_ids.append(modifier_id)
    return ExternalLine(
        id=_str(raw.get("id")),
        item_id=_str(item.get("id")),
        printed=raw.get("printed") is True or raw.get("printed") == "true",
        modifier_ids=modifier_ids,
    )


def parse_order(body: Any) -> ExternalOrder:
    """An order as ``GET /orders/{id}`` returns it (line items when expanded)."""
    if not isinstance(body, dict) or not _str(body.get("id")):
        raise PosError("MALFORMED_RESPONSE", "Clover's order has no id", execution=Execution.UNKNOWN)
    lines = [_line(row) for row in elements(body["lineItems"])] if "lineItems" in body else None
    return ExternalOrder(
        id=body["id"],
        total_minor=_int(body.get("total")),
        currency=_str(body.get("currency")),
        state=_str(body.get("state")),
        payment_state=_str(body.get("paymentState")),
        title=_str(body.get("title")),
        lines=lines,
    )


def parse_created_order(body: Any) -> ExternalOrder:
    """The answer of ``POST atomic_order/orders``. Its shape differs from a normal order
    (the items sit under ``orderCart``), so only the id is trusted; the order is read back
    with ``GET /orders/{id}`` before anything else happens."""
    if not isinstance(body, dict) or not _str(body.get("id")):
        # Clover answered 2xx, so an order very likely exists: unknown, not failed.
        raise PosError("MALFORMED_RESPONSE", "Clover's answer has no order id", execution=Execution.UNKNOWN)
    return ExternalOrder(
        id=body["id"], total_minor=None, currency=None, state=None, payment_state=None, title=None, lines=None
    )


def parse_print_event(body: Any) -> PrintRequest:
    if not isinstance(body, dict) or not _str(body.get("id")):
        raise PosError("MALFORMED_RESPONSE", "Clover's print event has no id", execution=Execution.UNKNOWN)
    order_ref = _obj(body.get("orderRef"))
    device_ref = _obj(body.get("deviceRef"))
    return PrintRequest(
        id=body["id"],
        state=_str(body.get("state")),
        order_id=_str(order_ref.get("id")),
        device_id=_str(device_ref.get("id")),
    )


def verify_order(request: PosOrderRequest, order: ExternalOrder) -> str | None:
    """Compare what Clover holds with what the customer confirmed. Returns the reason the
    order must be held for a person, or None when it matches."""
    if order.lines is None:
        return "ORDER_UNREADABLE"
    if Counter(line.item_id for line in order.lines) != Counter(line.item_id for line in request.lines):
        return "ITEMS_MISMATCH"
    wants_modifiers = any(line.modifier_ids for line in request.lines)
    if wants_modifiers and all(line.modifier_ids is None for line in order.lines):
        # Clover did not say which modifiers the lines carry: unverified is not verified.
        return "MODIFIERS_UNVERIFIED"
    got = Counter((line.item_id, tuple(sorted(line.modifier_ids or []))) for line in order.lines)
    want = Counter((line.item_id, tuple(sorted(line.modifier_ids))) for line in request.lines)
    if got != want:
        return "MODIFIERS_MISMATCH"
    if order.currency is not None and order.currency.upper() != request.currency.upper():
        return "CURRENCY_MISMATCH"
    if order.total_minor is None or order.total_minor != request.expected_total_minor:
        return "TOTAL_MISMATCH"
    if order.payment_state not in (None, "OPEN"):
        return "UNEXPECTED_PAYMENT_STATE"
    if order.state is None:
        # Clover: an order without a state is hidden from the Orders app on the device.
        return "ORDER_HIDDEN"
    return None


def printed_summary(order: ExternalOrder) -> str:
    """ "all", "some" or "none" of the order's line items are marked printed by Clover."""
    lines = order.lines or []
    printed = sum(1 for line in lines if line.printed)
    if lines and printed == len(lines):
        return "all"
    return "some" if printed else "none"
