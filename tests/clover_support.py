"""A stand-in for Clover's HTTP API, and helpers for the Clover tests.

Nothing here talks to Clover. ``FakeClover`` answers the endpoints the integration calls,
shaped after Clover's public documentation; every id, token and payload is synthetic. Where
the documentation is silent (the checkout answer's total, how modifications come back, the
order search filter) the fake encodes this integration's *assumption*, so a green test here
is not proof of Clover's behaviour: those points are sandbox contract tests.
"""

from __future__ import annotations

import json
import uuid
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select, update

from app.ai.fake_llm import ScriptedLLM
from app.config import get_settings
from app.db.session import get_sessionmaker, set_tenant
from app.main import create_app
from app.models import Order, PosConnection, PosOperation, PosOrderLink, Restaurant
from app.services import cart as cart_service
from app.services import catalog, conversations, orders
from app.services.money import tax_on
from tests.conftest import ADMIN_HEADERS, OPEN_NOW, InMemorySecretStore, RecordingSender, create_tenant, new_wa_id

APP_ID = "SYNTHAPPID0001"
APP_SECRET = "synthetic-app-secret"
WEBHOOK_AUTH = "synthetic-webhook-auth-code"
TEST_TOKEN = "synthetic-sandbox-test-token"
REDIRECT_URI = "https://pingora.test/v1/integrations/clover/oauth/callback"
API = "https://apisandbox.dev.clover.com"

# A small synthetic catalog. Prices are cents.
BURGER, FRIES, TEA, HIDDEN, WEIGHED = (
    "ITEMBURGER001",
    "ITEMFRIES0001",
    "ITEMTEA000001",
    "ITEMHIDDEN001",
    "ITEMWEIGHED01",
)
DONENESS, EXTRAS = "GROUPDONENESS", "GROUPEXTRAS00"
MEDIUM, WELL, BACON, CHEESE = "MODMEDIUM0001", "MODWELLDONE01", "MODBACON00001", "MODCHEESE0001"
PICKUP, DINE_IN = "OTYPEPICKUP01", "OTYPEDINEIN01"


def _refs(*ids: str) -> dict[str, Any]:
    return {"elements": [{"id": i} for i in ids]}


class FakeClover:
    """One synthetic Clover merchant behind an ``httpx.MockTransport``."""

    def __init__(self, merchant_id: str | None = None, tax_bps: int = 825) -> None:
        self.merchant_id = merchant_id or ("SYNTH" + uuid.uuid4().hex[:8].upper())
        self.merchant_name = "Synthetic Test Kitchen"
        self.tax_bps = tax_bps
        self.requests: list[tuple[str, str]] = []
        self.bodies: list[tuple[str, str, Any]] = []
        self.auth_headers: list[str | None] = []
        self.access_tokens: set[str] = {TEST_TOKEN}
        self.refresh_tokens: set[str] = set()
        self.used_refresh_tokens: set[str] = set()
        self.codes: dict[str, str] = {}  # authorization code -> merchant id
        self.orders: dict[str, dict[str, Any]] = {}
        self.print_events: dict[str, dict[str, Any]] = {}
        self.print_state = "CREATED"
        self.auto_mark_printed = False
        self.include_modifications = True  # False: only expand=lineItems.modifications returns them
        self.refuse_nested_expand = False  # True: Clover answers 400 to expand=lineItems.modifications
        self.created_state: str | None = "open"
        self.created_payment_state = "OPEN"
        self._next: dict[tuple[str, str], deque[Any]] = {}
        self._tokens_issued = 0
        self.categories = [
            {"id": "CATBURGERS001", "name": "Burgers", "sortOrder": 1},
            {"id": "CATSIDES00001", "name": "Sides & Drinks", "sortOrder": 2},
        ]
        self.items = [
            {
                "id": BURGER,
                "name": "Classic Burger",
                "price": 1200,
                "priceType": "FIXED",
                "categories": _refs("CATBURGERS001"),
                "modifierGroups": _refs(DONENESS, EXTRAS),
            },
            {"id": FRIES, "name": "Fries", "price": 450, "priceType": "FIXED", "categories": _refs("CATSIDES00001")},
            {"id": TEA, "name": "Iced Tea", "price": 300, "priceType": "FIXED", "categories": _refs("CATSIDES00001")},
            {"id": HIDDEN, "name": "Staff Meal", "price": 100, "priceType": "FIXED", "hidden": True},
            {"id": WEIGHED, "name": "Salad by weight", "price": 900, "priceType": "PER_UNIT"},
        ]
        self.modifier_groups = [
            {
                "id": DONENESS,
                "name": "Doneness",
                "minRequired": 1,
                "maxAllowed": 1,
                "modifiers": {
                    "elements": [
                        {"id": MEDIUM, "name": "Medium", "price": 0},
                        {"id": WELL, "name": "Well done", "price": 0},
                    ]
                },
            },
            {
                "id": EXTRAS,
                "name": "Extras",
                "minRequired": 0,
                "modifiers": {
                    "elements": [
                        {"id": BACON, "name": "Bacon", "price": 200},
                        {"id": CHEESE, "name": "Cheese", "price": 100},
                    ]
                },
            },
        ]
        self.order_types = [
            {"id": PICKUP, "label": "Online Pickup", "isDefault": False},
            {"id": DINE_IN, "label": "Dine In", "isDefault": True},
        ]

    # --- Test controls ----------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def script(self, method: str, suffix: str, *behaviours: Any) -> None:
        """Queue behaviours for the next calls to an endpoint: an ``httpx.Response`` to return
        instead, an exception to raise before anything happens, or ``"lost"``: carry the
        request out, then lose the answer (a read timeout)."""
        self._next.setdefault((method, suffix), deque()).extend(behaviours)

    def issue_code(self, merchant_id: str | None = None) -> str:
        code = "code-" + uuid.uuid4().hex
        self.codes[code] = merchant_id or self.merchant_id
        return code

    def expire_access_tokens(self) -> None:
        self.access_tokens = {TEST_TOKEN} if TEST_TOKEN in self.access_tokens else set()

    def count(self, method: str, suffix: str) -> int:
        return sum(1 for m, path in self.requests if m == method and path.endswith(suffix))

    def mark_printed(self, order_id: str, *, only_first: bool = False) -> None:
        lines = self.orders[order_id]["lineItems"]["elements"]
        for line in lines[:1] if only_first else lines:
            line["printed"] = True

    # --- The API ------------------------------------------------------------------------------

    def _token_pair(self) -> dict[str, Any]:
        self._tokens_issued += 1
        access, refresh = f"access-{uuid.uuid4().hex}", f"refresh-{uuid.uuid4().hex}"
        self.access_tokens.add(access)
        self.refresh_tokens.add(refresh)
        return {
            "access_token": access,
            "access_token_expiration": 4_102_444_800,  # 2100-01-01, in seconds
            "refresh_token": refresh,
            "refresh_token_expiration": 4_102_444_800,
        }

    def _price(self, cart: dict[str, Any]) -> tuple[list[dict[str, Any]], int] | None:
        items = {i["id"]: i for i in self.items}
        modifiers = {m["id"]: m for g in self.modifier_groups for m in g["modifiers"]["elements"]}
        lines, subtotal = [], 0
        for raw in cart.get("lineItems", []):
            item = items.get(raw.get("item", {}).get("id"))
            if item is None:
                return None
            mods = []
            for mod in raw.get("modifications", []):
                modifier = modifiers.get(mod.get("modifier", {}).get("id"))
                if modifier is None:
                    return None
                mods.append(
                    {
                        "id": "MODN" + uuid.uuid4().hex[:9].upper(),
                        "modifier": {"id": modifier["id"]},
                        "amount": modifier["price"],
                    }
                )
                subtotal += modifier["price"]
            subtotal += item["price"]
            lines.append(
                {
                    "id": "LINE" + uuid.uuid4().hex[:9].upper(),
                    "item": {"id": item["id"]},
                    "name": item["name"],
                    "price": item["price"],
                    "printed": False,
                    "note": raw.get("note"),
                    "modifications": {"elements": mods},
                }
            )
        return lines, subtotal + tax_on(subtotal, self.tax_bps)

    def _order_view(self, order: dict[str, Any], expand: str) -> dict[str, Any]:
        view = {k: v for k, v in order.items() if k != "lineItems"}
        if expand.startswith("lineItems"):
            nested = expand == "lineItems.modifications" or self.include_modifications
            view["lineItems"] = {
                "elements": [
                    {k: v for k, v in line.items() if nested or k != "modifications"}
                    for line in order["lineItems"]["elements"]
                ]
            }
        return view

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.requests.append((method, path))
        self.auth_headers.append(request.headers.get("authorization"))
        assert request.headers.get("user-agent"), "Clover requires a User-Agent"
        assert str(request.url).startswith(API), f"request left the sandbox API host: {request.url}"
        body = json.loads(request.content) if request.content else None
        self.bodies.append((method, path, body))

        lost = False
        for (m, suffix), queue in self._next.items():
            if m == method and path.endswith(suffix) and queue:
                behaviour = queue.popleft()
                if isinstance(behaviour, httpx.Response):
                    return behaviour
                if isinstance(behaviour, Exception):
                    raise behaviour
                lost = behaviour == "lost"
                break
        response = self._route(request, method, path, body)
        if lost:
            raise httpx.ReadTimeout("the answer was lost", request=request)
        return response

    def _route(self, request: httpx.Request, method: str, path: str, body: Any) -> httpx.Response:
        if path == "/oauth/v2/token":
            merchant = self.codes.pop(body.get("code"), None)
            if body.get("client_id") != APP_ID or body.get("client_secret") != APP_SECRET or merchant is None:
                return httpx.Response(401, json={"message": "invalid code"})
            return httpx.Response(200, json=self._token_pair())
        if path == "/oauth/v2/refresh":
            token = body.get("refresh_token")
            if token in self.used_refresh_tokens:
                return httpx.Response(401, json={"message": "used"}, headers={"X-Clover-Recovery-Available": "true"})
            if token not in self.refresh_tokens:
                return httpx.Response(401, json={"message": "invalid refresh token"})
            self.refresh_tokens.discard(token)
            self.used_refresh_tokens.add(token)
            return httpx.Response(200, json=self._token_pair())
        if path == "/oauth/v2/recovery":
            if body.get("client_secret") != APP_SECRET or body.get("recovery_token") not in self.used_refresh_tokens:
                return httpx.Response(401, json={"message": "invalid recovery token"})
            return httpx.Response(200, json=self._token_pair())

        prefix = f"/v3/merchants/{self.merchant_id}"
        token = (request.headers.get("authorization") or "").removeprefix("Bearer ")
        if token not in self.access_tokens:
            return httpx.Response(401, json={"message": "401 Unauthorized"})
        if not (path == prefix or path.startswith(prefix + "/")):
            return httpx.Response(401, json={"message": "401 Unauthorized"})  # another merchant's data
        rest = path[len(prefix) :].strip("/")
        params = request.url.params

        def page(rows: list[dict[str, Any]]) -> httpx.Response:
            limit, offset = int(params.get("limit", "100")), int(params.get("offset", "0"))
            return httpx.Response(200, json={"elements": rows[offset : offset + limit]})

        if method == "GET" and rest == "":
            return httpx.Response(200, json={"id": self.merchant_id, "name": self.merchant_name})
        if method == "GET" and rest == "categories":
            return page(self.categories)
        if method == "GET" and rest == "items":
            return page(self.items)
        if method == "GET" and rest == "modifier_groups":
            return page(self.modifier_groups)
        if method == "GET" and rest == "order_types":
            return page(self.order_types)
        if method == "POST" and rest == "atomic_order/checkouts":
            priced = self._price(body["orderCart"])
            if priced is None:
                return httpx.Response(400, json={"message": "unknown item"})
            return httpx.Response(200, json={"total": priced[1]})
        if method == "POST" and rest == "atomic_order/orders":
            priced = self._price(body["orderCart"])
            if priced is None:
                return httpx.Response(400, json={"message": "unknown item"})
            order_id = "ORD" + uuid.uuid4().hex[:10].upper()
            self.orders[order_id] = {
                "id": order_id,
                "currency": "USD",
                "total": priced[1],
                "title": body["orderCart"].get("title"),
                "note": body["orderCart"].get("note"),
                "state": self.created_state,
                "paymentState": self.created_payment_state,
                "orderType": body["orderCart"].get("orderType"),
                "lineItems": {"elements": priced[0]},
            }
            return httpx.Response(200, json={"id": order_id, "orderCart": body["orderCart"]})
        if method == "GET" and rest == "orders":
            wanted = [f.removeprefix("title=") for f in params.get_list("filter") if f.startswith("title=")]
            rows = [o for o in self.orders.values() if not wanted or o.get("title") in wanted]
            return page([self._order_view(o, "") for o in rows])
        if method == "GET" and rest.startswith("orders/"):
            order = self.orders.get(rest.removeprefix("orders/"))
            if order is None:
                return httpx.Response(404, json={"message": "Not Found"})
            expand = params.get("expand", "")
            if expand == "lineItems.modifications" and self.refuse_nested_expand:
                return httpx.Response(400, json={"message": "invalid expand"})
            return httpx.Response(200, json=self._order_view(order, expand))
        if method == "POST" and rest == "print_event":
            order_id = body["orderRef"]["id"]
            if order_id not in self.orders:
                return httpx.Response(400, json={"message": "unknown order"})
            event_id = "PRT" + uuid.uuid4().hex[:10].upper()
            self.print_events[event_id] = {
                "id": event_id,
                "orderRef": {"id": order_id},
                "deviceRef": {"id": "DEVICE0000001"},
                "state": self.print_state,
            }
            if self.auto_mark_printed:
                self.mark_printed(order_id)
            return httpx.Response(200, json=self.print_events[event_id])
        if method == "GET" and rest.startswith("print_event/"):
            event = self.print_events.get(rest.removeprefix("print_event/"))
            if event is None:
                return httpx.Response(404, json={"message": "The print event is missing."})
            return httpx.Response(200, json=event)
        return httpx.Response(404, json={"message": "Not Found"})


# --- The app with Clover switched on -------------------------------------------------------------


def clover_settings(**overrides: Any) -> Any:
    values = {
        "clover_enabled": True,
        "clover_env": "sandbox",
        "clover_client_id": APP_ID,
        "clover_client_secret": APP_SECRET,
        "clover_redirect_uri": REDIRECT_URI,
        "clover_webhook_auth_code": WEBHOOK_AUTH,
        "clover_quote_enabled": True,
        "clover_create_orders_enabled": True,
        "clover_print_enabled": True,
        "clover_sandbox_test_access_token": TEST_TOKEN,
    }
    values.update(overrides)
    return get_settings().model_copy(update=_secret_values(values))


def _secret_values(values: dict[str, Any]) -> dict[str, Any]:
    from pydantic import SecretStr

    secret = ("clover_client_secret", "clover_webhook_auth_code", "clover_sandbox_test_access_token")
    return {k: SecretStr(v) if k in secret and isinstance(v, str) else v for k, v in values.items()}


@dataclass
class CloverApp:
    client: httpx.AsyncClient
    app: Any
    fake: FakeClover
    secrets: InMemorySecretStore
    sender: RecordingSender
    offset: timedelta = field(default_factory=timedelta)

    def advance(self, **delta: float) -> None:
        """Move the POS worker's clock forward (retries and reconciliation are time based)."""
        self.offset += timedelta(**delta)
        offset = self.offset
        self.worker.processor._now = lambda: datetime.now(UTC) + offset

    @property
    def service(self) -> Any:
        return self.app.state.clover

    @property
    def worker(self) -> Any:
        return self.app.state.pos_worker

    async def work(self, passes: int = 1) -> None:
        for _ in range(passes):
            await self.worker.run_once()


async def _no_sleep(_: float) -> None:
    return None


@asynccontextmanager
async def clover_app(fake: FakeClover | None = None, **overrides: Any) -> AsyncIterator[CloverApp]:
    """The application with Clover enabled, wired to a fake Clover. Background workers stay
    off: tests run the POS worker pass by pass."""
    fake = fake or FakeClover()
    settings = clover_settings(clover_sandbox_test_merchant_id=fake.merchant_id, **overrides)
    secrets, sender = InMemorySecretStore(), RecordingSender()
    app = create_app(
        settings,
        llm=ScriptedLLM(),
        sender=sender,
        secret_store=secrets,
        clover_http=httpx.AsyncClient(transport=fake.transport()),
    )
    async with app.router.lifespan_context(app):
        # The POS worker serves every connection in the database. Connections left behind by
        # earlier tests point at other fake merchants, so they are retired first.
        async with get_sessionmaker()() as s:
            await s.execute(update(PosConnection).values(status="disconnected"))
            await s.commit()
        if app.state.clover is not None:
            app.state.clover.client._sleep = _no_sleep  # retries of safe requests do not wait
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://pingora.test") as client:
            yield CloverApp(client=client, app=app, fake=fake, secrets=secrets, sender=sender)


# --- Scenario helpers ----------------------------------------------------------------------------


async def new_restaurant(client: httpx.AsyncClient, name: str = "Clover Test Kitchen") -> tuple[str, str]:
    """A fresh tenant and restaurant, open all week, taxed at 8.25% like the fake merchant."""
    tenant_id, rid = await create_tenant(client, f"{name} {uuid.uuid4().hex[:6]}")
    patched = await client.patch(f"/v1/restaurants/{rid}", headers=ADMIN_HEADERS, json={"tax_rate_bps": 825})
    assert patched.status_code == 200, patched.text
    hours = [{"day_of_week": d, "opens_at": "11:00:00", "closes_at": "22:00:00"} for d in range(7)]
    put = await client.put(f"/v1/restaurants/{rid}/hours", headers=ADMIN_HEADERS, json=hours)
    assert put.status_code == 200, put.text
    return tenant_id, rid


async def connect(ctx: CloverApp, rid: str, *, activate: bool = True, **settings: Any) -> dict[str, Any]:
    """Connect ``rid`` to the fake merchant with the sandbox test token, import the menu and
    (by default) switch order routing on."""
    base = f"/v1/restaurants/{rid}/integrations/clover"
    connected = await ctx.client.post(f"{base}/connect/sandbox-token", headers=ADMIN_HEADERS)
    assert connected.status_code == 200, connected.text
    if not activate:
        return connected.json()
    patch = {"order_type_id": PICKUP, "menu_mirror": True, "create_orders": True, **settings}
    updated = await ctx.client.patch(f"{base}/settings", headers=ADMIN_HEADERS, json=patch)
    assert updated.status_code == 200, updated.text
    synced = await ctx.client.post(f"{base}/sync", headers=ADMIN_HEADERS)
    assert synced.status_code == 200, synced.text
    active = await ctx.client.patch(f"{base}/settings", headers=ADMIN_HEADERS, json={"active": True})
    assert active.status_code == 200, active.text
    return active.json()


async def place_order(rid: str, lines: list[tuple[str, int, list[str]]] | None = None) -> uuid.UUID:
    """Place and commit an order the way the assistant does: cart, quote, confirm."""
    lines = lines or [("Classic Burger", 2, ["Medium", "Bacon"]), ("Iced Tea", 1, [])]
    async with get_sessionmaker()() as s:
        r = await s.get(Restaurant, uuid.UUID(rid))
        assert r is not None
        await set_tenant(s, r.tenant_id)
        restaurant = await catalog.get_restaurant(s, r.id)
        customer = await conversations.upsert_customer(s, r.tenant_id, wa_id=new_wa_id(), name="Priya")
        conv = await conversations.get_or_open_conversation(
            s, tenant_id=r.tenant_id, restaurant_id=r.id, customer=customer, channel="whatsapp", channel_account_id=None
        )
        cart = await cart_service.get_or_create_cart(s, conv)
        for name, quantity, options in lines:
            await cart_service.add_item(s, restaurant, cart, item_ref=name, quantity=quantity, options=options)
        cart_service.set_pickup(restaurant, cart, pickup_time="7:00 pm", customer_name="Priya", now=OPEN_NOW)
        order = await orders.place_order_from_cart(s, restaurant, conv, cart, now=OPEN_NOW)
        await s.commit()
        return order.id


async def load_link(rid: str, order_id: uuid.UUID) -> tuple[PosOrderLink, list[PosOperation], Order]:
    async with get_sessionmaker()() as s:
        r = await s.get(Restaurant, uuid.UUID(rid))
        assert r is not None
        await set_tenant(s, r.tenant_id)
        link = await s.scalar(select(PosOrderLink).where(PosOrderLink.order_id == order_id))
        assert link is not None, "the order has no POS link"
        operations = list(
            await s.scalars(
                select(PosOperation).where(PosOperation.order_link_id == link.id).order_by(PosOperation.created_at)
            )
        )
        order = await s.get(Order, order_id)
        assert order is not None
        return link, operations, order


async def load_connection(rid: str) -> PosConnection:
    async with get_sessionmaker()() as s:
        connection = await s.scalar(select(PosConnection).where(PosConnection.restaurant_id == uuid.UUID(rid)))
        assert connection is not None
        return connection
