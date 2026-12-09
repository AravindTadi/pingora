"""Catalog: restaurants, menus, items and option groups (read side)."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Menu, MenuCategory, MenuItem, MenuItemOptionGroup, Restaurant
from app.services.errors import NotFoundError
from app.services.money import format_money


async def get_restaurant(session: AsyncSession, restaurant_id: uuid.UUID) -> Restaurant:
    restaurant = await session.scalar(
        select(Restaurant).options(selectinload(Restaurant.hours)).where(Restaurant.id == restaurant_id)
    )
    if restaurant is None:
        raise NotFoundError("Restaurant not found", restaurant_id=str(restaurant_id))
    return restaurant


def _menu_tree_query(restaurant: Restaurant) -> Select[Any]:
    return (
        select(Menu)
        .where(Menu.tenant_id == restaurant.tenant_id, Menu.restaurant_id == restaurant.id)
        .options(
            selectinload(Menu.categories)
            .selectinload(MenuCategory.items)
            .selectinload(MenuItem.option_groups)
            .selectinload(MenuItemOptionGroup.options)
        )
        .order_by(Menu.sort_order, Menu.name)
    )


async def get_menu_tree(session: AsyncSession, restaurant: Restaurant, *, active_only: bool = True) -> list[Menu]:
    query = _menu_tree_query(restaurant)
    if active_only:
        query = query.where(Menu.is_active.is_(True))
    return list((await session.scalars(query)).unique().all())


def _item_query(restaurant: Restaurant) -> Select[Any]:
    return (
        select(MenuItem)
        .where(
            MenuItem.tenant_id == restaurant.tenant_id,
            MenuItem.restaurant_id == restaurant.id,
            MenuItem.is_archived.is_(False),
        )
        .options(
            selectinload(MenuItem.category),
            selectinload(MenuItem.option_groups).selectinload(MenuItemOptionGroup.options),
        )
    )


async def get_item(session: AsyncSession, restaurant: Restaurant, ref: str | uuid.UUID) -> MenuItem:
    """Look an item up by short code ("M04"), UUID or exact name (case-insensitive)."""
    query = _item_query(restaurant)
    ref_str = str(ref).strip()
    try:
        item_uuid = uuid.UUID(ref_str)
        query = query.where(MenuItem.id == item_uuid)
    except ValueError:
        query = query.where((MenuItem.code.ilike(ref_str)) | (MenuItem.name.ilike(ref_str)))
    item = (await session.scalars(query)).first()
    if item is None:
        raise NotFoundError(f"No menu item matches {ref_str!r}", code="ITEM_NOT_FOUND", item=ref_str)
    return item


async def get_items_by_ids(
    session: AsyncSession, restaurant: Restaurant, ids: list[uuid.UUID]
) -> dict[uuid.UUID, MenuItem]:
    if not ids:
        return {}
    rows = await session.scalars(_item_query(restaurant).where(MenuItem.id.in_(ids)))
    return {item.id: item for item in rows}


_WORD = re.compile(r"[a-z0-9]+")


@dataclass
class SearchHit:
    item: MenuItem
    score: float


async def search_menu(
    session: AsyncSession,
    restaurant: Restaurant,
    *,
    query: str | None = None,
    tags: list[str] | None = None,
    max_price_minor: int | None = None,
    category: str | None = None,
    include_unavailable: bool = False,
    limit: int = 8,
) -> list[SearchHit]:
    """Keyword search with simple scoring.

    Menus under ~150 items fit in memory, so we score in Python. For larger menus swap
    this for pg_trgm / pgvector hybrid search behind the same signature.
    """
    items = list((await session.scalars(_item_query(restaurant))).all())
    terms = [t for t in _WORD.findall((query or "").lower()) if len(t) > 1]
    wanted_tags = {t.lower() for t in tags or []}
    hits: list[SearchHit] = []
    for item in items:
        if not include_unavailable and not item.is_available:
            continue
        if max_price_minor is not None and item.price_minor > max_price_minor:
            continue
        if wanted_tags and not wanted_tags.issubset({t.lower() for t in item.tags}):
            continue
        if category and category.lower() not in item.category.name.lower():
            continue
        score = 1.0
        if terms:
            name = item.name.lower()
            haystack = " ".join(
                [name, (item.description or "").lower(), " ".join(item.tags).lower(), item.category.name.lower()]
            )
            matched = 0.0
            for term in terms:
                stem = term.rstrip("s") if len(term) > 3 else term
                if stem in name:
                    matched += 3
                elif stem in haystack:
                    matched += 1
            if matched == 0:
                continue
            score = matched / len(terms)
        hits.append(SearchHit(item, score))
    hits.sort(key=lambda h: (-h.score, h.item.sort_order, h.item.name))
    return hits[:limit]


def item_summary(item: MenuItem) -> dict[str, object]:
    return {
        "code": item.code,
        "name": item.name,
        "price": format_money(item.price_minor, item.currency),
        "category": item.category.name if item.category else None,
        "tags": item.tags,
        "available": item.is_available,
        "has_options": bool(item.option_groups),
        "short_description": (item.description or "")[:140] or None,
    }


def item_details(item: MenuItem) -> dict[str, object]:
    return {
        "code": item.code,
        "name": item.name,
        "description": item.description,
        "price": format_money(item.price_minor, item.currency),
        "category": item.category.name if item.category else None,
        "tags": item.tags,
        "allergens": item.allergens,
        "calories": item.calories,
        "available": item.is_available,
        "option_groups": [
            {
                "group_id": str(group.id),
                "name": group.name,
                "required": group.required,
                "min_select": group.min_select,
                "max_select": group.max_select,
                "options": [
                    {
                        "option_id": str(opt.id),
                        "name": opt.name,
                        "price_delta": format_money(opt.price_delta_minor, item.currency)
                        if opt.price_delta_minor
                        else None,
                        "default": opt.is_default,
                        "available": opt.is_available,
                    }
                    for opt in group.options
                ],
            }
            for group in item.option_groups
        ],
    }


def compact_menu_index(menus: list[Menu]) -> str:
    """One line per item for the system prompt: code, name, price, flags."""
    lines: list[str] = []
    for menu in menus:
        for category in menu.categories:
            visible = [i for i in category.items if not i.is_archived]
            if not visible:
                continue
            lines.append(f"## {category.name}")
            for item in visible:
                flags = []
                if item.option_groups:
                    flags.append("options")
                if not item.is_available:
                    flags.append("SOLD OUT")
                flags.extend(t for t in item.tags if t in {"vegetarian", "vegan", "spicy", "gluten-free"})
                suffix = f" [{', '.join(flags)}]" if flags else ""
                lines.append(f"{item.code} | {item.name} | {format_money(item.price_minor, item.currency)}{suffix}")
    return "\n".join(lines)
