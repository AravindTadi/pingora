"""The Clover provider: every Clover REST call the application makes, for one connection
at a time, with that connection's own token.

A call names the connection it is for; the token is looked up from that connection and
nothing else, so one merchant's token can never be used with another merchant's id. A 401
means Clover did not carry the request out, so it is retried once with a refreshed token,
also for a mutation. Nothing else about a mutation is ever retried here.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.integrations.pos.clover import catalog as clover_catalog
from app.integrations.pos.clover import orders as clover_orders
from app.integrations.pos.clover.client import CloverClient, Sleep, elements, merchant_path
from app.integrations.pos.clover.config import CloverConfig
from app.integrations.pos.clover.oauth import CloverOAuth
from app.integrations.pos.clover.tokens import TokenManager
from app.integrations.pos.types import (
    Capability,
    ExternalOrder,
    MenuSnapshot,
    OrderType,
    PosAuthError,
    PosError,
    PosOrderRequest,
    PrintRequest,
    ProviderQuote,
)
from app.integrations.secrets import SecretStore
from app.models import PosConnection

QUOTE_TTL_SECONDS = 300.0


class CloverService:
    capabilities = frozenset({Capability.MENU_SYNC, Capability.QUOTE, Capability.CREATE_ORDER, Capability.PRINT})

    def __init__(
        self,
        settings: Settings,
        *,
        secrets: SecretStore,
        sessionmaker: Callable[[], async_sessionmaker[AsyncSession]],
        http: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.config = CloverConfig.from_settings(settings)
        self.client = CloverClient(self.config, http, sleep=sleep)
        self.oauth = CloverOAuth(self.client)
        self.tokens = TokenManager(settings, self.config, self.oauth, secrets, sessionmaker, clock=clock)
        self._clock = clock
        self._quotes: dict[tuple[str, str], tuple[ProviderQuote, float]] = {}

    async def aclose(self) -> None:
        await self.client.aclose()

    # --- Transport ------------------------------------------------------------------------

    def _check(self, connection: PosConnection) -> None:
        if connection.environment != self.config.env:
            raise PosError("ENVIRONMENT_MISMATCH", "The connection belongs to another Clover environment")

    async def _call(
        self,
        connection: PosConnection,
        method: str,
        *parts: str,
        operation: str,
        safe: bool,
        params: list[tuple[str, str]] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        self._check(connection)
        path = merchant_path(connection.merchant_id, *parts)
        key = str(connection.id)
        token = await self.tokens.access_token(connection.id)
        try:
            return await self.client.request(
                method, path, operation=operation, safe=safe, token=token, limit_key=key, params=params, json=json
            )
        except PosAuthError as exc:
            if exc.code != "UNAUTHORIZED":
                raise
            token = await self.tokens.access_token(connection.id, rejected=token)
            return await self.client.request(
                method, path, operation=operation, safe=safe, token=token, limit_key=key, params=params, json=json
            )

    async def _list(
        self,
        connection: PosConnection,
        *parts: str,
        operation: str,
        params: list[tuple[str, str]] | None = None,
        page_size: int = 200,
        max_pages: int = 100,
    ) -> list[dict[str, Any]]:
        self._check(connection)
        path = merchant_path(connection.merchant_id, *parts)
        key = str(connection.id)
        token = await self.tokens.access_token(connection.id)
        try:
            return await self.client.get_all(
                path,
                operation=operation,
                token=token,
                limit_key=key,
                params=params,
                page_size=page_size,
                max_pages=max_pages,
            )
        except PosAuthError as exc:
            if exc.code != "UNAUTHORIZED":
                raise
            token = await self.tokens.access_token(connection.id, rejected=token)
            return await self.client.get_all(
                path,
                operation=operation,
                token=token,
                limit_key=key,
                params=params,
                page_size=page_size,
                max_pages=max_pages,
            )

    # --- Merchant -------------------------------------------------------------------------

    async def merchant_with_token(self, merchant_id: str, token: str) -> dict[str, Any]:
        """Read a merchant with a token that is not stored yet (the OAuth callback)."""
        body = await self.client.request(
            "GET", merchant_path(merchant_id), operation="merchant.get", safe=True, token=token, limit_key=merchant_id
        )
        return body if isinstance(body, dict) else {}

    async def get_merchant(self, connection: PosConnection) -> dict[str, Any]:
        body = await self._call(connection, "GET", operation="merchant.get", safe=True)
        return body if isinstance(body, dict) else {}

    async def list_order_types(self, connection: PosConnection) -> list[OrderType]:
        rows = await self._list(
            connection, "order_types", operation="order_types.list", params=[("expand", "categories")]
        )
        return clover_catalog.parse_order_types(rows)

    # --- Menu -----------------------------------------------------------------------------

    async def sync_menu(self, connection: PosConnection) -> MenuSnapshot:
        """Read the whole catalog. Any failure raises: there is no partial snapshot."""
        merchant = await self.get_merchant(connection)
        categories = await self._list(connection, "categories", operation="categories.list")
        items = await self._list(
            connection, "items", operation="items.list", params=[("expand", "categories,modifierGroups")]
        )
        raw_groups = await self._list(
            connection,
            "modifier_groups",
            operation="modifier_groups.list",
            params=[("expand", "modifiers")],
            page_size=100,
        )
        groups = []
        for raw in raw_groups:
            modifiers = elements(raw.get("modifiers"))
            if clover_catalog.needs_modifier_refetch(raw) and isinstance(raw.get("id"), str):
                # An expanded list stops at 100 rows; read this group's modifiers on their own.
                modifiers = await self._list(
                    connection, "modifier_groups", raw["id"], "modifiers", operation="modifiers.list_by_group"
                )
            group = clover_catalog.normalize_modifier_group(raw, modifiers)
            if group is not None:
                groups.append(group)
        order_types = await self._list(
            connection, "order_types", operation="order_types.list", params=[("expand", "categories")]
        )
        return clover_catalog.normalize_catalog(
            merchant={**merchant, "id": connection.merchant_id},
            categories=categories,
            items=items,
            modifier_groups=groups,
            order_types=order_types,
        )

    # --- Orders ---------------------------------------------------------------------------

    async def quote(self, connection: PosConnection, request: PosOrderRequest, *, fresh: bool = False) -> ProviderQuote:
        """Clover's own total for the cart (atomic checkout). Creates nothing in the POS.
        ``fresh`` skips the short cache: used right before an order is created."""
        body = clover_orders.build_order_cart(request)
        # The title carries the order's marker; a quote is about the cart, not the order.
        body["orderCart"].pop("title", None)
        key = (str(connection.id), request.payload_hash())
        cached = self._quotes.get(key)
        if not fresh and cached is not None and cached[1] > self._clock():
            return cached[0]
        answer = await self._call(
            connection, "POST", "atomic_order", "checkouts", operation="atomic_order.checkout", safe=True, json=body
        )
        quote = clover_orders.parse_quote(answer)
        if len(self._quotes) > 1000:
            self._quotes.clear()
        self._quotes[key] = (quote, self._clock() + QUOTE_TTL_SECONDS)
        return quote

    async def create_order(self, connection: PosConnection, request: PosOrderRequest) -> ExternalOrder:
        """Create the order with all its items in one request. Sent once: on anything but a
        clean refusal the caller must reconcile, never call this again."""
        answer = await self._call(
            connection,
            "POST",
            "atomic_order",
            "orders",
            operation="atomic_order.create",
            safe=False,
            json=clover_orders.build_order_cart(request),
        )
        return clover_orders.parse_created_order(answer)

    async def get_order(
        self, connection: PosConnection, order_id: str, *, modifiers: bool = False
    ) -> ExternalOrder | None:
        """Read an order with its line items; None when Clover has no such order.

        ``modifiers`` asks for each line's modifications as well, for verifying an order
        that has them. Clover documents ``expand=lineItems``; whether that includes the
        modifications is not stated, so when they are missing the order is read once more
        with the nested expansion. If Clover refuses that, the first answer stands and the
        caller treats the modifiers as unverified.
        """

        async def read(expand: str) -> Any:
            return await self._call(
                connection, "GET", "orders", order_id, operation="orders.get", safe=True, params=[("expand", expand)]
            )

        try:
            order = clover_orders.parse_order(await read("lineItems"))
        except PosError as exc:
            if exc.code == "NOT_FOUND":
                return None
            raise
        if modifiers and any(line.modifier_ids is None for line in order.lines or []):
            try:
                return clover_orders.parse_order(await read("lineItems.modifications"))
            except PosError as exc:
                if exc.code not in ("REJECTED", "NOT_FOUND"):
                    raise
        return order

    async def find_orders_by_title(self, connection: PosConnection, title: str, since_ms: int) -> list[ExternalOrder]:
        """Orders created since ``since_ms`` whose title is exactly ``title``.

        The filters narrow the search on Clover's side; the title is compared again here,
        so a filter Clover ignored cannot turn another order into a match.
        """
        rows = await self._list(
            connection,
            "orders",
            operation="orders.find",
            params=[("filter", f"title={title}"), ("filter", f"createdTime>={since_ms}")],
            page_size=100,
            max_pages=5,
        )
        return [clover_orders.parse_order(row) for row in rows if row.get("title") == title and row.get("id")]

    # --- Printing -------------------------------------------------------------------------

    async def request_print(self, connection: PosConnection, order_id: str) -> PrintRequest:
        """Ask Clover to print the order on the merchant's default firing device. Sent once."""
        answer = await self._call(
            connection,
            "POST",
            "print_event",
            operation="print_event.create",
            safe=False,
            json={"orderRef": {"id": order_id}},
        )
        event = clover_orders.parse_print_event(answer)
        if event.order_id not in (None, order_id):
            raise PosError("PRINT_EVENT_MISMATCH", "Clover's print event is for another order")
        return event

    async def get_print_event(self, connection: PosConnection, event_id: str) -> PrintRequest | None:
        """A pending or failed print event. None once Clover has dropped it, which happens
        after a successful print and also after an hour unprinted: it proves nothing."""
        try:
            body = await self._call(connection, "GET", "print_event", event_id, operation="print_event.get", safe=True)
        except PosError as exc:
            if exc.code == "NOT_FOUND":
                return None
            raise
        try:
            return clover_orders.parse_print_event(body)
        except PosError:
            return None  # e.g. {"message": "The print event is missing."}
