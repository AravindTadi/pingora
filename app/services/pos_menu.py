"""Mirroring a Clover merchant's menu into Pingora's menu tables.

Clover stays the authority: this only reads from Clover and writes to Pingora. A sync
first stores a complete snapshot of the catalog; only a complete snapshot becomes the
active one, so a failed read never erases a working menu. When the owner turns
``menu_mirror`` on, the active snapshot is written into the ordinary menu tables in one
transaction, and ``pos_menu_link`` records which Clover id each row mirrors.

Rows are matched by Clover id, never by name, with one exception: inside an item that a
person linked by hand, its existing option groups and options are matched by name once, so
they keep their ids and open carts stay valid.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.integrations.pos.clover.service import CloverService
from app.integrations.pos.types import CatalogModifierGroup, MenuSnapshot, PosError
from app.logging_config import get_logger
from app.models import (
    Menu,
    MenuCategory,
    MenuItem,
    MenuItemOption,
    MenuItemOptionGroup,
    PosCatalogSnapshot,
    PosConnection,
    PosConnectionStatus,
    PosMenuLink,
    Restaurant,
)
from app.services.errors import Conflict, NotFoundError, ValidationFailed

log = get_logger(__name__)

KEEP_SNAPSHOTS = 5
STALE_AFTER = timedelta(minutes=60)
UNCATEGORIZED = "__uncategorized__"
MENU_NAME = "Clover menu"


@dataclass
class ApplyResult:
    created: int = 0
    updated: int = 0
    archived: int = 0

    def to_dict(self) -> dict[str, int]:
        return {"created": self.created, "updated": self.updated, "archived": self.archived}


# --- Snapshots --------------------------------------------------------------------------------


async def store_snapshot(
    session: AsyncSession, connection: PosConnection, snapshot: MenuSnapshot
) -> PosCatalogSnapshot:
    latest = await session.scalar(
        select(func.max(PosCatalogSnapshot.version)).where(
            PosCatalogSnapshot.tenant_id == connection.tenant_id, PosCatalogSnapshot.connection_id == connection.id
        )
    )
    row = PosCatalogSnapshot(
        tenant_id=connection.tenant_id,
        connection_id=connection.id,
        version=(latest or 0) + 1,
        checksum=snapshot.checksum(),
        item_count=len(snapshot.items),
        issues=snapshot.issues,
        data=snapshot.to_dict(),
    )
    session.add(row)
    now = datetime.now(UTC)
    connection.active_snapshot_version = row.version
    connection.menu_sync_status = "ok"
    connection.last_menu_sync_at = now
    connection.menu_sync_requested_at = None
    connection.last_error_code = None
    if snapshot.merchant_name:
        connection.merchant_name = snapshot.merchant_name[:200]
    if snapshot.currency:
        connection.currency = snapshot.currency[:3].upper()
    await session.execute(
        delete(PosCatalogSnapshot).where(
            PosCatalogSnapshot.tenant_id == connection.tenant_id,
            PosCatalogSnapshot.connection_id == connection.id,
            PosCatalogSnapshot.version <= row.version - KEEP_SNAPSHOTS,
        )
    )
    await session.flush()
    return row


async def active_snapshot_row(session: AsyncSession, connection: PosConnection) -> PosCatalogSnapshot | None:
    if connection.active_snapshot_version is None:
        return None
    return await session.scalar(
        select(PosCatalogSnapshot).where(
            PosCatalogSnapshot.tenant_id == connection.tenant_id,
            PosCatalogSnapshot.connection_id == connection.id,
            PosCatalogSnapshot.version == connection.active_snapshot_version,
        )
    )


async def run_sync(
    session: AsyncSession, restaurant: Restaurant, connection: PosConnection, service: CloverService
) -> dict[str, Any]:
    """Read the catalog from Clover, store it, and mirror it when the owner asked for that.

    On a provider failure the failure is committed on the connection and the error raised;
    the previous snapshot and the menu stay exactly as they were.
    """
    locked = await session.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"pos-menu-sync:{connection.id}"}
    )
    if not locked:
        raise Conflict("A menu sync is already running", code="SYNC_IN_PROGRESS")
    try:
        snapshot = await service.sync_menu(connection)
    except PosError as exc:
        connection.menu_sync_status = "failed"
        connection.menu_sync_requested_at = None
        connection.last_error_code = exc.code
        await session.commit()
        raise
    row = await store_snapshot(session, connection, snapshot)
    if connection.order_type_id and connection.order_type_id not in {t.id for t in snapshot.order_types}:
        # The merchant removed the order type we send orders with: stop routing until the
        # owner picks one again.
        log.warning("clover.order_type_gone", connection_id=str(connection.id))
        connection.order_type_id = connection.order_type_label = None
        connection.last_error_code = "ORDER_TYPE_MISSING"
        if connection.status == PosConnectionStatus.ACTIVE:
            connection.status = PosConnectionStatus.PENDING_SETUP
    applied = None
    if (connection.settings or {}).get("menu_mirror"):
        applied = (await apply_snapshot(session, restaurant, connection, snapshot)).to_dict()
    await session.flush()
    return {
        "version": row.version,
        "item_count": row.item_count,
        "issues": snapshot.issues,
        "mirrored": applied,
        "order_types": [{"id": t.id, "label": t.label, "is_default": t.is_default} for t in snapshot.order_types],
    }


# --- Mirror -----------------------------------------------------------------------------------


class _Links:
    """The connection's menu links, indexed both ways, with adds and removals tracked."""

    def __init__(self, session: AsyncSession, connection: PosConnection, rows: list[PosMenuLink]) -> None:
        self._session = session
        self._connection = connection
        self.by_local: dict[tuple[str, uuid.UUID], PosMenuLink] = {(r.kind, r.local_id): r for r in rows}

    def pos_id(self, kind: str, local_id: uuid.UUID) -> str | None:
        link = self.by_local.get((kind, local_id))
        return link.pos_id if link else None

    def locals_of(self, kind: str) -> dict[str, list[uuid.UUID]]:
        out: dict[str, list[uuid.UUID]] = defaultdict(list)
        for (k, local_id), link in self.by_local.items():
            if k == kind:
                out[link.pos_id].append(local_id)
        return out

    def add(self, kind: str, local_id: uuid.UUID, pos_id: str) -> None:
        existing = self.by_local.get((kind, local_id))
        if existing is not None:
            existing.pos_id = pos_id
            return
        link = PosMenuLink(
            tenant_id=self._connection.tenant_id,
            connection_id=self._connection.id,
            kind=kind,
            local_id=local_id,
            pos_id=pos_id,
        )
        self._session.add(link)
        self.by_local[(kind, local_id)] = link

    async def remove(self, kind: str, local_id: uuid.UUID) -> None:
        link = self.by_local.pop((kind, local_id), None)
        if link is not None:
            await self._session.delete(link)


async def _load_links(session: AsyncSession, connection: PosConnection) -> _Links:
    rows = list(
        await session.scalars(
            select(PosMenuLink).where(
                PosMenuLink.tenant_id == connection.tenant_id, PosMenuLink.connection_id == connection.id
            )
        )
    )
    return _Links(session, connection, rows)


def _limits(group: CatalogModifierGroup) -> tuple[int, int]:
    """Clover's minRequired / maxAllowed as Pingora's min_select / max_select (max >= 1, >= min)."""
    minimum = max(group.min_required, 0)
    maximum = group.max_allowed if group.max_allowed is not None else max(len(group.modifiers), 1)
    return minimum, max(maximum, minimum, 1)


async def _mirror_groups(item: MenuItem, groups: list[CatalogModifierGroup], links: _Links) -> None:
    existing = list(item.option_groups)
    kept: set[uuid.UUID] = set()
    for position, group in enumerate(g for g in groups if g.modifiers):
        local = next((x for x in existing if links.pos_id("group", x.id) == group.id), None)
        if local is None:
            local = next(
                (
                    x
                    for x in existing
                    if x.id not in kept and links.pos_id("group", x.id) is None and x.name.lower() == group.name.lower()
                ),
                None,
            )
        minimum, maximum = _limits(group)
        if local is None:
            local = MenuItemOptionGroup(id=uuid.uuid4(), tenant_id=item.tenant_id, name=group.name[:100], options=[])
            item.option_groups.append(local)
        local.name = group.name[:100]
        # Raise max before min can exceed it, and the other way round, for the check constraint.
        local.max_select, local.min_select, local.sort_order = maximum, minimum, position
        links.add("group", local.id, group.id)
        kept.add(local.id)

        options = list(local.options)
        kept_options: set[uuid.UUID] = set()
        for order, modifier in enumerate(group.modifiers):
            option = next((o for o in options if links.pos_id("option", o.id) == modifier.id), None)
            if option is None:
                option = next(
                    (
                        o
                        for o in options
                        if o.id not in kept_options
                        and links.pos_id("option", o.id) is None
                        and o.name.lower() == modifier.name.lower()
                    ),
                    None,
                )
            if option is None:
                option = MenuItemOption(id=uuid.uuid4(), tenant_id=item.tenant_id, is_default=False)
                local.options.append(option)
            option.name = modifier.name[:100]
            option.price_delta_minor = modifier.price_minor
            option.is_available = modifier.available
            option.sort_order = order
            links.add("option", option.id, modifier.id)
            kept_options.add(option.id)
        for option in options:
            if option.id not in kept_options:
                await links.remove("option", option.id)
                local.options.remove(option)
    for stale in existing:
        if stale.id not in kept:
            for option in stale.options:
                await links.remove("option", option.id)
            await links.remove("group", stale.id)
            item.option_groups.remove(stale)


async def apply_snapshot(
    session: AsyncSession, restaurant: Restaurant, connection: PosConnection, snapshot: MenuSnapshot
) -> ApplyResult:
    """Write the snapshot into the menu tables. Runs in the caller's transaction, so the
    menu changes all at once or not at all."""
    result = ApplyResult()
    links = await _load_links(session, connection)
    tenant = (Menu.tenant_id == restaurant.tenant_id, Menu.restaurant_id == restaurant.id)

    menus = {m.id: m for m in await session.scalars(select(Menu).where(*tenant))}
    categories = {
        c.id: c
        for c in await session.scalars(
            select(MenuCategory).where(MenuCategory.tenant_id == restaurant.tenant_id, MenuCategory.menu_id.in_(menus))
        )
    }
    items = {
        i.id: i
        for i in await session.scalars(
            select(MenuItem)
            .where(MenuItem.tenant_id == restaurant.tenant_id, MenuItem.restaurant_id == restaurant.id)
            .options(selectinload(MenuItem.option_groups).selectinload(MenuItemOptionGroup.options))
        )
    }

    async def resolve(kind: str, existing: dict[uuid.UUID, Any]) -> dict[str, Any]:
        """pos id -> local row, dropping links whose row was deleted since."""
        found: dict[str, Any] = {}
        for pos_id, local_ids in links.locals_of(kind).items():
            for local_id in local_ids:
                if local_id in existing:
                    found.setdefault(pos_id, existing[local_id])
                else:
                    await links.remove(kind, local_id)
        return found

    menu = (await resolve("menu", menus)).get(snapshot.merchant_id)
    if menu is None:
        menu = Menu(
            id=uuid.uuid4(),
            tenant_id=restaurant.tenant_id,
            restaurant_id=restaurant.id,
            name=MENU_NAME,
            is_active=True,
            sort_order=100,
        )
        session.add(menu)
        links.add("menu", menu.id, snapshot.merchant_id)

    category_by_pos = await resolve("category", categories)

    def category_for(pos_id: str, name: str, sort_order: int) -> MenuCategory:
        local = category_by_pos.get(pos_id)
        if local is None:
            local = MenuCategory(id=uuid.uuid4(), tenant_id=restaurant.tenant_id, menu_id=menu.id)
            session.add(local)
            links.add("category", local.id, pos_id)
            category_by_pos[pos_id] = local
        local.name, local.sort_order = name[:200], sort_order
        return local

    for category in snapshot.categories:
        category_for(category.id, category.name, category.sort_order)
    order_of = {c.id: (c.sort_order, c.name) for c in snapshot.categories}
    mirrored_category_ids = {c.id for c in category_by_pos.values()}

    item_by_pos = await resolve("item", items)
    codes = {i.code for i in items.values()}
    counter = 1

    def next_code() -> str:
        nonlocal counter
        while f"C{counter:03d}" in codes:
            counter += 1
        code = f"C{counter:03d}"
        codes.add(code)
        return code

    groups = {g.id: g for g in snapshot.modifier_groups}
    for entry in snapshot.items:
        ranked = sorted((c for c in entry.category_ids if c in order_of), key=lambda c: order_of[c])
        target = category_by_pos[ranked[0]] if ranked else category_for(UNCATEGORIZED, "Other", 10_000)
        mirrored_category_ids.add(target.id)
        local = item_by_pos.get(entry.id)
        if local is None:
            local = MenuItem(
                id=uuid.uuid4(),
                tenant_id=restaurant.tenant_id,
                restaurant_id=restaurant.id,
                category_id=target.id,
                code=next_code(),
                currency=restaurant.currency,
                tags=[],
                allergens=[],
                option_groups=[],
            )
            session.add(local)
            links.add("item", local.id, entry.id)
            result.created += 1
        else:
            # An item a person linked by hand stays in the category they put it in.
            if local.category_id in mirrored_category_ids:
                local.category_id = target.id
            result.updated += 1
        local.name = entry.name[:200]
        local.price_minor = entry.price_minor
        local.is_available = entry.available
        local.is_archived = False
        await _mirror_groups(local, [groups[g] for g in entry.modifier_group_ids if g in groups], links)

    current = {entry.id for entry in snapshot.items}
    for pos_id, local in item_by_pos.items():
        if pos_id not in current and not local.is_archived:
            local.is_archived = True  # gone, hidden or no longer orderable in Clover
            result.archived += 1
    await session.flush()
    log.info("clover.menu_mirrored", connection_id=str(connection.id), **result.to_dict())
    return result


async def apply_active(session: AsyncSession, restaurant: Restaurant, connection: PosConnection) -> ApplyResult | None:
    row = await active_snapshot_row(session, connection)
    if row is None:
        return None
    return await apply_snapshot(session, restaurant, connection, MenuSnapshot.from_dict(row.data))


async def link_item(
    session: AsyncSession,
    restaurant: Restaurant,
    connection: PosConnection,
    *,
    menu_item_id: uuid.UUID,
    pos_item_id: str,
) -> None:
    """Declare that an existing menu item IS a given Clover item. From the next mirror on,
    its name, price, availability and options come from Clover."""
    item = await session.scalar(
        select(MenuItem).where(
            MenuItem.tenant_id == restaurant.tenant_id,
            MenuItem.restaurant_id == restaurant.id,
            MenuItem.id == menu_item_id,
        )
    )
    if item is None:
        raise NotFoundError("Menu item not found", code="ITEM_NOT_FOUND")
    row = await active_snapshot_row(session, connection)
    if row is None:
        raise Conflict("Sync the Clover menu first", code="MENU_NOT_SYNCED")
    if pos_item_id not in {entry["id"] for entry in row.data.get("items", [])}:
        raise ValidationFailed("That Clover item is not in the synced menu", code="UNKNOWN_POS_ITEM")
    links = await _load_links(session, connection)
    holders = [local_id for local_id in links.locals_of("item").get(pos_item_id, []) if local_id != item.id]
    if holders:
        raise Conflict("That Clover item is already linked to another menu item", code="POS_ITEM_ALREADY_LINKED")
    links.add("item", item.id, pos_item_id)
    await session.flush()


# --- Lookups and health -----------------------------------------------------------------------


async def pos_ids(
    session: AsyncSession, connection: PosConnection, kind: str, local_ids: set[uuid.UUID]
) -> dict[uuid.UUID, str]:
    if not local_ids:
        return {}
    rows = await session.execute(
        select(PosMenuLink.local_id, PosMenuLink.pos_id).where(
            PosMenuLink.tenant_id == connection.tenant_id,
            PosMenuLink.connection_id == connection.id,
            PosMenuLink.kind == kind,
            PosMenuLink.local_id.in_(local_ids),
        )
    )
    return {local_id: pos_id for local_id, pos_id in rows}


async def menu_health(session: AsyncSession, restaurant: Restaurant, connection: PosConnection) -> dict[str, Any]:
    row = await active_snapshot_row(session, connection)
    items = list(
        await session.scalars(
            select(MenuItem).where(
                MenuItem.tenant_id == restaurant.tenant_id,
                MenuItem.restaurant_id == restaurant.id,
                MenuItem.is_archived.is_(False),
            )
        )
    )
    linked = await pos_ids(session, connection, "item", {i.id for i in items})
    unlinked = [i for i in items if i.id not in linked]
    last = connection.last_menu_sync_at
    return {
        "menu_mirror": bool((connection.settings or {}).get("menu_mirror")),
        "version": row.version if row else None,
        "fetched_at": row.fetched_at if row else None,
        "stale": last is None or datetime.now(UTC) - last > STALE_AFTER,
        "clover_item_count": row.item_count if row else 0,
        "linked_item_count": len(linked),
        # Items the assistant still offers that Clover does not know: they cannot be ordered
        # while orders go to Clover.
        "unlinked_items": [{"id": str(i.id), "code": i.code, "name": i.name} for i in unlinked[:100]],
        "issues": row.issues if row else [],
        "clover_items": [
            {"id": entry["id"], "name": entry["name"], "price_minor": entry["price_minor"]}
            for entry in (row.data.get("items", []) if row else [])
        ],
    }
