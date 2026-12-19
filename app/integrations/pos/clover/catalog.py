"""Turn Clover inventory into a ``MenuSnapshot``. Pure functions: no I/O.

Read-only: Clover stays the authority for items, modifiers and prices. Only items this
integration can order safely are kept (visible, fixed price, every modifier group known);
the rest are listed in ``issues`` so the owner sees what was left out and why.

Field names follow the API reference (inventory.GetItems, modifier.GetModifierGroups,
merchant.GetOrderTypes). Prices are integers in cents.
"""

from __future__ import annotations

from typing import Any

from app.integrations.pos.clover.client import elements
from app.integrations.pos.types import (
    CatalogCategory,
    CatalogItem,
    CatalogModifier,
    CatalogModifierGroup,
    MenuSnapshot,
    OrderType,
)

# Clover returns at most this many rows of an expanded (nested) collection, and offset and
# limit do not apply to it. A nested list this long may be cut short.
NESTED_LIMIT = 100


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _ids(value: Any) -> list[str]:
    return [row["id"] for row in elements(value) if _str(row.get("id"))]


def needs_modifier_refetch(group: dict[str, Any]) -> bool:
    """True when a group's expanded modifiers may be incomplete and must be read on their own."""
    return len(elements(group.get("modifiers"))) >= NESTED_LIMIT


def normalize_modifier_group(raw: dict[str, Any], modifiers: list[dict[str, Any]]) -> CatalogModifierGroup | None:
    group_id, name = _str(raw.get("id")), _str(raw.get("name"))
    if group_id is None or name is None:
        return None
    parsed = []
    for row in modifiers:
        modifier_id, modifier_name = _str(row.get("id")), _str(row.get("name"))
        if modifier_id is None or modifier_name is None:
            continue
        price = _int(row.get("price"))
        parsed.append(
            CatalogModifier(
                id=modifier_id,
                name=modifier_name,
                price_minor=price if price is not None else 0,
                available=row.get("available") is not False,  # Clover's default is true
            )
        )
    minimum = _int(raw.get("minRequired")) or 0
    maximum = _int(raw.get("maxAllowed"))
    return CatalogModifierGroup(
        id=group_id,
        name=name,
        min_required=max(minimum, 0),
        max_allowed=maximum if maximum is not None and maximum >= 1 else None,
        modifiers=parsed,
    )


def parse_order_types(rows: list[dict[str, Any]]) -> list[OrderType]:
    return [
        OrderType(
            id=row["id"],
            label=_str(row.get("label")) or _str(row.get("labelKey")) or row["id"],
            is_default=row.get("isDefault") is True,
            is_hidden=row.get("isHidden") is True,
            filter_categories=row.get("filterCategories") is True,
            category_ids=_ids(row.get("categories")),
        )
        for row in rows
        if _str(row.get("id")) and row.get("isDeleted") is not True
    ]


def normalize_catalog(
    *,
    merchant: dict[str, Any],
    categories: list[dict[str, Any]],
    items: list[dict[str, Any]],
    modifier_groups: list[CatalogModifierGroup],
    order_types: list[dict[str, Any]],
) -> MenuSnapshot:
    issues: list[dict[str, str]] = []

    def issue(code: str, name: str, detail: str) -> None:
        issues.append({"code": code, "name": name, "detail": detail})

    parsed_categories = [
        CatalogCategory(id=row["id"], name=row["name"], sort_order=_int(row.get("sortOrder")) or 0)
        for row in categories
        if _str(row.get("id")) and _str(row.get("name")) and row.get("deleted") is not True
    ]
    category_ids = {c.id for c in parsed_categories}
    groups = {g.id: g for g in modifier_groups}
    unsatisfiable: set[str] = set()
    for group in modifier_groups:
        available = sum(1 for m in group.modifiers if m.available)
        if group.min_required > available:
            unsatisfiable.add(group.id)
            issue(
                "GROUP_UNSATISFIABLE",
                group.name,
                f"needs {group.min_required} choices but only {available} are available",
            )
        if group.max_allowed is not None and group.max_allowed < group.min_required:
            issue("GROUP_LIMITS_INVALID", group.name, "maxAllowed is below minRequired")

    parsed_items: list[CatalogItem] = []
    for row in items:
        item_id, name = _str(row.get("id")), _str(row.get("name"))
        if item_id is None or name is None or row.get("deleted") is True:
            continue  # a deleted item is simply absent: the mirror archives it
        if row.get("hidden") is True:
            issue("ITEM_HIDDEN", name, "hidden in Clover, so not offered")
            continue
        price_type = row.get("priceType")
        if price_type not in (None, "FIXED"):
            issue("UNSUPPORTED_PRICE_TYPE", name, f"price type {price_type} is not supported yet")
            continue
        price = _int(row.get("price"))
        if price is None or price < 0:
            issue("INVALID_PRICE", name, "no usable price")
            continue
        group_ids = _ids(row.get("modifierGroups"))
        missing = [g for g in group_ids if g not in groups]
        if missing or len(group_ids) >= NESTED_LIMIT:
            issue("MODIFIER_GROUPS_INCOMPLETE", name, "its modifier groups could not be read completely")
            continue
        if any(g in unsatisfiable for g in group_ids):
            issue("REQUIRED_CHOICE_UNAVAILABLE", name, "a required modifier group has too few available choices")
            continue
        parsed_items.append(
            CatalogItem(
                id=item_id,
                name=name,
                price_minor=price,
                available=row.get("available") is not False,
                category_ids=[c for c in _ids(row.get("categories")) if c in category_ids],
                modifier_group_ids=group_ids,
            )
        )

    used_groups = {g for item in parsed_items for g in item.modifier_group_ids}
    return MenuSnapshot(
        merchant_id=str(merchant.get("id") or ""),
        merchant_name=_str(merchant.get("name")),
        currency=_str(merchant.get("defaultCurrency")),
        categories=parsed_categories,
        items=parsed_items,
        modifier_groups=[g for g in modifier_groups if g.id in used_groups],
        order_types=parse_order_types(order_types),
        issues=issues,
    )
