"""Output guardrails: every dollar amount the assistant writes must be grounded."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

from app.models import Menu
from app.services.cart import CartQuote
from app.services.money import format_money

_MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*|\d+)(?:\.(\d{1,2}))?")


def _to_minor(match: re.Match[str]) -> int:
    dollars = int(match.group(1).replace(",", ""))
    cents = int((match.group(2) or "0").ljust(2, "0"))
    return dollars * 100 + cents


def amounts_in(text: str) -> set[int]:
    return {_to_minor(m) for m in _MONEY.finditer(text)}


def allowed_amounts(
    menus: Iterable[Menu], quote: CartQuote | None, tool_results: Iterable[dict[str, Any]], context_text: str = ""
) -> set[int]:
    allowed: set[int] = set()
    for menu in menus:
        for category in menu.categories:
            for item in category.items:
                allowed.add(item.price_minor)
                for group in item.option_groups:
                    for opt in group.options:
                        allowed.add(abs(opt.price_delta_minor))
                        allowed.add(item.price_minor + opt.price_delta_minor)
    if quote is not None:
        allowed.update({quote.subtotal_minor, quote.tax_minor, quote.total_minor, quote.fees_minor})
        for line in quote.lines:
            allowed.update({line.unit_price_minor, line.line_total_minor})
    for result in tool_results:
        allowed.update(amounts_in(json.dumps(result, default=str)))
    allowed.update(amounts_in(context_text))
    return allowed


def ungrounded_amounts(reply: str, allowed: set[int]) -> list[str]:
    return [format_money(a) for a in sorted(amounts_in(reply) - allowed)]
