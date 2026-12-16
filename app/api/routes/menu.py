"""Admin API: menus, categories, items and option groups."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Response, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.api.deps import RestaurantDep, SessionDep
from app.models import Menu, MenuCategory, MenuItem, MenuItemOption, MenuItemOptionGroup, Restaurant
from app.schemas.restaurant import (
    AvailabilityUpdate,
    CategoryCreate,
    CategoryOut,
    CategoryUpdate,
    ItemCreate,
    ItemOut,
    ItemUpdate,
    MenuCreate,
    MenuOut,
    MenuUpdate,
    OptionGroupIn,
    OptionIn,
)
from app.services import catalog
from app.services.errors import Conflict

router = APIRouter(prefix="/v1/restaurants/{restaurant_id}", tags=["menu"])


async def _menu(session: SessionDep, restaurant: Restaurant, menu_id: uuid.UUID) -> Menu:
    menu = await session.scalar(
        select(Menu).where(
            Menu.tenant_id == restaurant.tenant_id, Menu.restaurant_id == restaurant.id, Menu.id == menu_id
        )
    )
    if menu is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Menu not found")
    return menu


async def _category(session: SessionDep, restaurant: Restaurant, category_id: uuid.UUID) -> MenuCategory:
    category = await session.scalar(
        select(MenuCategory)
        .join(Menu, Menu.id == MenuCategory.menu_id)
        .where(
            MenuCategory.tenant_id == restaurant.tenant_id,
            Menu.restaurant_id == restaurant.id,
            MenuCategory.id == category_id,
        )
    )
    if category is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
    return category


async def _category_tree(session: SessionDep, restaurant: Restaurant, category_id: uuid.UUID) -> MenuCategory:
    """The category with items, option groups and options loaded, ready to serialise."""
    category = await session.scalar(
        select(MenuCategory)
        .options(
            selectinload(MenuCategory.items)
            .selectinload(MenuItem.option_groups)
            .selectinload(MenuItemOptionGroup.options)
        )
        .where(MenuCategory.tenant_id == restaurant.tenant_id, MenuCategory.id == category_id)
        .execution_options(populate_existing=True)
    )
    assert category is not None
    return category


async def _item(session: SessionDep, restaurant: Restaurant, item_id: uuid.UUID) -> MenuItem:
    item = await session.scalar(
        select(MenuItem)
        .options(selectinload(MenuItem.option_groups).selectinload(MenuItemOptionGroup.options))
        .where(
            MenuItem.tenant_id == restaurant.tenant_id, MenuItem.restaurant_id == restaurant.id, MenuItem.id == item_id
        )
        .execution_options(populate_existing=True)
    )
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Item not found")
    return item


def _match_key(name: str) -> str:
    return name.strip().casefold()


def _pair_with_existing[In: (OptionGroupIn, OptionIn), Row: (MenuItemOptionGroup, MenuItemOption)](
    incoming: list[In], existing: list[Row]
) -> list[tuple[In, Row | None]]:
    """Pair each incoming entry with the stored row it refers to: by id when the payload
    carries one, otherwise by name (trimmed, case-insensitive). Each row is used once."""
    unclaimed = {row.id: row for row in existing}
    matched: dict[int, Row] = {}
    for index, entry in enumerate(incoming):
        if entry.id is not None and entry.id in unclaimed:
            matched[index] = unclaimed.pop(entry.id)
    for index, entry in enumerate(incoming):
        if index in matched:
            continue
        key = _match_key(entry.name)
        row = next((r for r in unclaimed.values() if _match_key(r.name) == key), None)
        if row is not None:
            matched[index] = unclaimed.pop(row.id)
    return [(entry, matched.get(index)) for index, entry in enumerate(incoming)]


def _sort_orders(incoming: list[OptionGroupIn] | list[OptionIn]) -> list[int]:
    """The sort_order to store for each entry. Kept as sent when that already fixes the
    order; when entries tie (clients often leave it at 0) the list position decides."""
    sent = [entry.sort_order for entry in incoming]
    if len(set(sent)) == len(sent):
        return sent
    ranked = sorted(range(len(sent)), key=lambda i: (sent[i], i))
    orders = [0] * len(sent)
    for rank, index in enumerate(ranked):
        orders[index] = rank
    return orders


def _sync_groups(
    restaurant: Restaurant, existing: list[MenuItemOptionGroup], groups: list[OptionGroupIn]
) -> list[MenuItemOptionGroup]:
    """Reconcile an item's option groups with the list sent by the client.

    Rows that are still wanted are updated in place and keep their ids, because open carts
    reference options by id. Only groups and options missing from the list are deleted
    (by the delete-orphan cascade, once the returned list is assigned to the item).
    """
    result = []
    for (g, group), group_order in zip(_pair_with_existing(groups, existing), _sort_orders(groups), strict=True):
        if g.max_select < g.min_select:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"{g.name}: max_select < min_select")
        if group is None:
            group = MenuItemOptionGroup(tenant_id=restaurant.tenant_id, options=[])
        group.name = g.name
        group.min_select = g.min_select
        group.max_select = g.max_select
        group.sort_order = group_order
        options = []
        for (o, option), option_order in zip(
            _pair_with_existing(g.options, group.options), _sort_orders(g.options), strict=True
        ):
            if option is None:
                option = MenuItemOption(tenant_id=restaurant.tenant_id)
            option.name = o.name
            option.price_delta_minor = o.price_delta_minor
            option.is_default = o.is_default
            option.is_available = o.is_available
            option.sort_order = option_order
            options.append(option)
        group.options = options
        result.append(group)
    return result


async def _refuse_if_items_remain(session: SessionDep, category_ids: list[uuid.UUID], *, what: str, code: str) -> None:
    """Deleting a category cascades to its items, and past orders point at those items.

    So a menu or category can only be deleted once it holds no item rows at all. The caller
    has locked the category rows, which keeps a concurrent request from adding an item.
    """
    if not category_ids:
        return
    active, archived = (
        await session.execute(
            select(
                func.count().filter(MenuItem.is_archived.is_(False)),
                func.count().filter(MenuItem.is_archived.is_(True)),
            ).where(MenuItem.category_id.in_(category_ids))
        )
    ).one()
    total = active + archived
    if total:
        count = f"{total} {'item' if total == 1 else 'items'}"
        if archived:
            count += f" ({archived} archived)" if active else ", all archived" if total > 1 else ", which is archived"
        raise Conflict(
            f"This {what} still contains {count}. Move them to another category first; "
            f"archived items count too, because past orders refer to them.",
            code=code,
            items=active,
            archived_items=archived,
        )


# --- Full menu tree ----------------------------------------------------------------------------


@router.get("/menu", response_model=list[MenuOut])
async def get_full_menu(restaurant: RestaurantDep, session: SessionDep) -> list[Menu]:
    return await catalog.get_menu_tree(session, restaurant, active_only=False)


# --- Menus ---------------------------------------------------------------------------------------


@router.post("/menus", response_model=MenuOut, status_code=status.HTTP_201_CREATED)
async def create_menu(body: MenuCreate, restaurant: RestaurantDep, session: SessionDep) -> Menu:
    menu = Menu(tenant_id=restaurant.tenant_id, restaurant_id=restaurant.id, categories=[], **body.model_dump())
    session.add(menu)
    await session.flush()
    return menu


@router.patch("/menus/{menu_id}", response_model=MenuOut)
async def update_menu(menu_id: uuid.UUID, body: MenuUpdate, restaurant: RestaurantDep, session: SessionDep) -> Menu:
    menu = await _menu(session, restaurant, menu_id)
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(menu, key, value)
    await session.flush()
    trees = await catalog.get_menu_tree(session, restaurant, active_only=False)
    return next(m for m in trees if m.id == menu.id)


@router.delete("/menus/{menu_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_menu(menu_id: uuid.UUID, restaurant: RestaurantDep, session: SessionDep) -> Response:
    menu = await _menu(session, restaurant, menu_id)
    # Lock the menu first: a category being added to it right now then waits for this delete
    # (its foreign-key check needs the menu row) instead of slipping in after the item check.
    await session.execute(select(Menu.id).where(Menu.id == menu.id).with_for_update())
    category_ids = list(
        await session.scalars(select(MenuCategory.id).where(MenuCategory.menu_id == menu.id).with_for_update())
    )
    await _refuse_if_items_remain(session, category_ids, what="menu", code="MENU_NOT_EMPTY")
    await session.delete(menu)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Categories ----------------------------------------------------------------------------------


@router.post("/menus/{menu_id}/categories", response_model=CategoryOut, status_code=201)
async def create_category(
    menu_id: uuid.UUID, body: CategoryCreate, restaurant: RestaurantDep, session: SessionDep
) -> MenuCategory:
    menu = await _menu(session, restaurant, menu_id)
    category = MenuCategory(tenant_id=restaurant.tenant_id, menu_id=menu.id, items=[], **body.model_dump())
    session.add(category)
    await session.flush()
    return category


@router.patch("/categories/{category_id}", response_model=CategoryOut)
async def update_category(
    category_id: uuid.UUID, body: CategoryUpdate, restaurant: RestaurantDep, session: SessionDep
) -> MenuCategory:
    category = await _category(session, restaurant, category_id)
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(category, key, value)
    await session.flush()
    return await _category_tree(session, restaurant, category.id)


@router.delete("/categories/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_category(category_id: uuid.UUID, restaurant: RestaurantDep, session: SessionDep) -> Response:
    category = await _category(session, restaurant, category_id)
    await session.execute(select(MenuCategory.id).where(MenuCategory.id == category.id).with_for_update())
    await _refuse_if_items_remain(session, [category.id], what="category", code="CATEGORY_NOT_EMPTY")
    await session.delete(category)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Items -----------------------------------------------------------------------------------------


@router.get("/items/{item_id}", response_model=ItemOut)
async def get_item(item_id: uuid.UUID, restaurant: RestaurantDep, session: SessionDep) -> MenuItem:
    return await _item(session, restaurant, item_id)


@router.post("/items", response_model=ItemOut, status_code=status.HTTP_201_CREATED)
async def create_item(body: ItemCreate, restaurant: RestaurantDep, session: SessionDep) -> MenuItem:
    await _category(session, restaurant, body.category_id)
    data = body.model_dump(exclude={"option_groups"})
    item = MenuItem(tenant_id=restaurant.tenant_id, restaurant_id=restaurant.id, currency=restaurant.currency, **data)
    item.option_groups = _sync_groups(restaurant, [], body.option_groups)
    session.add(item)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Item code {body.code!r} already exists") from exc
    return await _item(session, restaurant, item.id)


@router.patch("/items/{item_id}", response_model=ItemOut)
async def update_item(item_id: uuid.UUID, body: ItemUpdate, restaurant: RestaurantDep, session: SessionDep) -> MenuItem:
    item = await _item(session, restaurant, item_id)
    data = body.model_dump(exclude_unset=True, exclude={"option_groups"})
    if "category_id" in data and data["category_id"] is not None:
        await _category(session, restaurant, data["category_id"])
    for key, value in data.items():
        setattr(item, key, value)
    if body.option_groups is not None:
        item.option_groups = _sync_groups(restaurant, list(item.option_groups), body.option_groups)
    await session.flush()
    return await _item(session, restaurant, item.id)


@router.patch("/items/{item_id}/availability", response_model=ItemOut)
async def set_availability(
    item_id: uuid.UUID, body: AvailabilityUpdate, restaurant: RestaurantDep, session: SessionDep
) -> MenuItem:
    """One-tap "86" an item (sold out) or bring it back."""
    item = await _item(session, restaurant, item_id)
    item.is_available = body.is_available
    await session.flush()
    return item


@router.delete("/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def archive_item(item_id: uuid.UUID, restaurant: RestaurantDep, session: SessionDep) -> Response:
    """Archive rather than delete: past orders keep pointing at the item."""
    item = await _item(session, restaurant, item_id)
    item.is_archived = True
    item.is_available = False
    await session.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
