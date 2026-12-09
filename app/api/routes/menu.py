"""Admin API: menus, categories, items and option groups."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Response, status
from sqlalchemy import select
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
)
from app.services import catalog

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


def _build_groups(restaurant: Restaurant, groups: list[OptionGroupIn]) -> list[MenuItemOptionGroup]:
    built = []
    for g in groups:
        if g.max_select < g.min_select:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"{g.name}: max_select < min_select")
        group = MenuItemOptionGroup(
            tenant_id=restaurant.tenant_id,
            name=g.name,
            min_select=g.min_select,
            max_select=g.max_select,
            sort_order=g.sort_order,
        )
        group.options = [MenuItemOption(tenant_id=restaurant.tenant_id, **o.model_dump()) for o in g.options]
        built.append(group)
    return built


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
    await session.refresh(category, ["items"])
    return category


@router.delete("/categories/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_category(category_id: uuid.UUID, restaurant: RestaurantDep, session: SessionDep) -> Response:
    category = await _category(session, restaurant, category_id)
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
    item.option_groups = _build_groups(restaurant, body.option_groups)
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
        item.option_groups = _build_groups(restaurant, body.option_groups)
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
