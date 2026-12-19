"""Connecting a restaurant to Clover: OAuth, tokens, permissions, menu sync and webhooks.
Real Postgres, fake Clover (tests/clover_support.py: synthetic data only)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select, update

from app.db.session import get_sessionmaker, set_tenant
from app.models import MenuItem, PosOAuthAttempt, Restaurant
from app.services import pos_connections
from tests.clover_support import (
    APP_ID,
    APP_SECRET,
    BURGER,
    DINE_IN,
    FRIES,
    PICKUP,
    REDIRECT_URI,
    TEST_TOKEN,
    WEBHOOK_AUTH,
    CloverApp,
    FakeClover,
    clover_app,
    connect,
    load_connection,
    load_link,
    new_restaurant,
    place_order,
)
from tests.conftest import ADMIN_HEADERS

pytestmark = pytest.mark.usefixtures("engine_ready")

CALLBACK = "/v1/integrations/clover/oauth/callback"


def _base(rid: str) -> str:
    return f"/v1/restaurants/{rid}/integrations/clover"


async def _key(client: httpx.AsyncClient, tenant_id: str, role: str) -> dict[str, str]:
    created = await client.post(
        f"/v1/tenants/{tenant_id}/api-keys", headers=ADMIN_HEADERS, json={"name": f"{role} key", "role": role}
    )
    assert created.status_code == 201, created.text
    return {"Authorization": f"Bearer {created.json()['token']}"}


async def _start(ctx: CloverApp, rid: str, headers: dict[str, str] = ADMIN_HEADERS, **body: str) -> str:
    """Start a connect attempt and open its URL in the browser (the test client)."""
    started = await ctx.client.post(f"{_base(rid)}/connect", headers=headers, json=body or None)
    assert started.status_code == 200, started.text
    url = started.json()["authorize_url"]
    assert url.startswith("https://pingora.test/v1/integrations/clover/oauth/start?attempt=cla_")
    opened = await ctx.client.get(url)
    assert opened.status_code == 303, opened.text
    return opened.headers["location"]


async def _oauth_connect(ctx: CloverApp, rid: str, headers: dict[str, str] = ADMIN_HEADERS) -> httpx.Response:
    await _start(ctx, rid, headers)
    params = {"merchant_id": ctx.fake.merchant_id, "client_id": APP_ID, "code": ctx.fake.issue_code()}
    return await ctx.client.get(CALLBACK, params=params)


async def _menu_names(rid: str) -> dict[str, MenuItem]:
    async with get_sessionmaker()() as s:
        r = await s.get(Restaurant, uuid.UUID(rid))
        assert r is not None
        await set_tenant(s, r.tenant_id)
        rows = await s.scalars(select(MenuItem).where(MenuItem.restaurant_id == r.id))
        return {item.name: item for item in rows}


# --- Off by default ----------------------------------------------------------------------------


async def test_everything_is_404_while_clover_is_disabled() -> None:
    async with clover_app(clover_enabled=False) as ctx:
        _, rid = await new_restaurant(ctx.client)
        assert ctx.service is None and ctx.worker is None
        for method, path in [
            ("GET", _base(rid)),
            ("POST", f"{_base(rid)}/connect"),
            ("POST", f"{_base(rid)}/sync"),
            ("GET", "/v1/integrations/clover/oauth/start?attempt=x"),
            ("GET", CALLBACK),
            ("POST", "/v1/webhooks/clover"),
        ]:
            response = await ctx.client.request(method, path, headers=ADMIN_HEADERS, json={})
            assert response.status_code == 404, (method, path)
        assert not ctx.fake.requests


# --- OAuth -------------------------------------------------------------------------------------


async def test_oauth_connect_stores_tokens_in_the_secret_store_only(capsys: pytest.CaptureFixture[str]) -> None:
    async with clover_app() as ctx:
        _, rid = await new_restaurant(ctx.client)
        before = await ctx.client.get(_base(rid), headers=ADMIN_HEADERS)
        assert before.json()["connected"] is False and before.json()["oauth_configured"] is True

        location = await _start(ctx, rid)
        target = urlsplit(location)
        query = parse_qs(target.query)
        assert f"{target.scheme}://{target.netloc}{target.path}" == "https://sandbox.dev.clover.com/oauth/v2/authorize"
        assert query["client_id"] == [APP_ID] and query["redirect_uri"] == [REDIRECT_URI]
        assert APP_SECRET not in location
        cookie = next(c for c in ctx.client.cookies.jar if c.name == "pingora_clover_attempt")
        assert cookie.secure and cookie.path == "/v1/integrations/clover" and cookie.has_nonstandard_attr("HttpOnly")
        state = query["state"][0]
        assert state == pos_connections.attempt_state(cookie.value) and cookie.value not in location

        code = ctx.fake.issue_code()
        params = {"merchant_id": ctx.fake.merchant_id, "client_id": APP_ID, "code": code, "state": state}
        done = await ctx.client.get(CALLBACK, params=params)
        assert done.status_code == 200 and "Clover is connected" in done.text

        status = (await ctx.client.get(_base(rid), headers=ADMIN_HEADERS)).json()
        assert status["connected"] and status["status"] == "pending_setup"
        assert status["merchant_id"] == ctx.fake.merchant_id and status["merchant_name"] == "Synthetic Test Kitchen"
        assert status["missing_setup"] == ["order_type", "menu_sync"]

        connection = await load_connection(rid)
        stored = ctx.secrets.values[connection.credentials_secret_ref]
        assert stored["access_token"] in ctx.fake.access_tokens and stored["refresh_token"] in ctx.fake.refresh_tokens
        assert connection.token_version == 1 and connection.access_expires_at is not None
        assert f"/clover/sandbox/{ctx.fake.merchant_id}" in connection.credentials_secret_ref
        # No token, code or secret in any API answer or log line.
        leaks = [stored["access_token"], stored["refresh_token"], APP_SECRET, code, cookie.value]
        logged = capsys.readouterr()
        for secret in leaks:
            assert secret not in str(status) and secret not in done.text
            assert secret not in logged.out and secret not in logged.err

        # The same callback again (a replay, or the back button) connects nothing.
        ctx.client.cookies.set(
            "pingora_clover_attempt", cookie.value, domain="pingora.test", path="/v1/integrations/clover"
        )
        replay = await ctx.client.get(CALLBACK, params={**params, "code": ctx.fake.issue_code()})
        assert replay.status_code == 400 and "attempt_used" in replay.text


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("no_cookie", "invalid_attempt"),
        ("state", "state_mismatch"),
        ("no_code", "denied"),
        ("client", "wrong_app"),
        ("bad_code", "exchange_failed"),
        ("other_merchant", "merchant_check_failed"),
        ("expired", "attempt_expired"),
        ("expected", "unexpected_merchant"),
    ],
)
async def test_oauth_callback_refuses(change: str, reason: str) -> None:
    async with clover_app() as ctx:
        tenant_id, rid = await new_restaurant(ctx.client)
        body = {"expected_merchant_id": "SOMEOTHERMERCH"} if change == "expected" else {}
        await _start(ctx, rid, **body)
        params = {"merchant_id": ctx.fake.merchant_id, "client_id": APP_ID, "code": ctx.fake.issue_code()}
        if change == "no_cookie":
            ctx.client.cookies.clear()  # a link opened in a browser that did not start the attempt
        elif change == "state":
            params["state"] = "0" * 64
        elif change == "no_code":
            del params["code"]
        elif change == "client":
            params["client_id"] = "ANOTHERAPP0001"
        elif change == "bad_code":
            params["code"] = "made-up"
        elif change == "other_merchant":
            # A valid code, but the merchant in the query string is not the one that approved.
            params["merchant_id"] = "VICTIMMERCHANT"
        elif change == "expired":
            async with get_sessionmaker()() as s:
                await set_tenant(s, uuid.UUID(tenant_id))
                past = datetime.now(UTC) - timedelta(seconds=1)
                await s.execute(update(PosOAuthAttempt).values(expires_at=past))
                await s.commit()
        failed = await ctx.client.get(CALLBACK, params=params)
        assert failed.status_code == 400 and reason in failed.text
        status = (await ctx.client.get(_base(rid), headers=ADMIN_HEADERS)).json()
        assert status["connected"] is False and not ctx.secrets.values


async def test_launch_from_clover_and_stale_start_links_connect_nothing() -> None:
    async with clover_app(clover_admin_return_url="https://admin.pingora.test/settings?tab=pos") as ctx:
        _, rid = await new_restaurant(ctx.client)
        launch = await ctx.client.get(
            "/v1/integrations/clover/launch",
            params={"merchant_id": ctx.fake.merchant_id, "code": ctx.fake.issue_code()},
        )
        assert launch.status_code == 303
        assert launch.headers["location"] == "https://admin.pingora.test/settings?tab=pos&clover=launch"
        stale = await ctx.client.get(
            "/v1/integrations/clover/oauth/start", params={"attempt": "cla_" + "0" * 32 + "_x"}
        )
        assert stale.headers["location"].endswith("clover=error&reason=invalid_attempt")
        assert not ctx.fake.requests  # nothing was exchanged with Clover
        assert (await ctx.client.get(_base(rid), headers=ADMIN_HEADERS)).json()["connected"] is False

        done = await _oauth_connect(ctx, rid)
        assert done.status_code == 303 and done.headers["location"].endswith("&clover=connected")


async def test_a_merchant_belongs_to_one_restaurant_and_tenants_are_isolated() -> None:
    async with clover_app() as ctx:
        tenant_a, rid_a = await new_restaurant(ctx.client, "Tenant A")
        tenant_b, rid_b = await new_restaurant(ctx.client, "Tenant B")
        owner_a, owner_b = await _key(ctx.client, tenant_a, "owner"), await _key(ctx.client, tenant_b, "owner")
        assert (await _oauth_connect(ctx, rid_a, owner_a)).status_code == 200

        # Tenant B cannot see or touch tenant A's connection, even knowing the restaurant id.
        for method, path in [
            ("GET", _base(rid_a)),
            ("POST", f"{_base(rid_a)}/disconnect"),
            ("POST", f"{_base(rid_a)}/sync"),
        ]:
            assert (await ctx.client.request(method, path, headers=owner_b)).status_code == 404
        # ...and cannot attach the same merchant to its own restaurant.
        taken = await _oauth_connect(ctx, rid_b, owner_b)
        assert taken.status_code == 400 and "merchant_in_use" in taken.text
        assert (await ctx.client.get(_base(rid_b), headers=owner_b)).json()["connected"] is False
        assert len(ctx.secrets.values) == 1

        # Reconnecting never swaps in a different merchant silently.
        other = await ctx.client.post(
            f"{_base(rid_a)}/connect", headers=owner_a, json={"expected_merchant_id": "DIFFERENTMERCH"}
        )
        assert other.status_code == 409 and other.json()["detail"]["error"] == "DIFFERENT_MERCHANT"


async def test_permissions() -> None:
    async with clover_app() as ctx:
        tenant_id, rid = await new_restaurant(ctx.client)
        owner, manager, staff = [await _key(ctx.client, tenant_id, role) for role in ("owner", "manager", "staff")]
        base = _base(rid)

        assert (await ctx.client.get(base)).status_code == 401
        assert (await ctx.client.get(base, headers=staff)).status_code == 403
        assert (await ctx.client.get(base, headers=manager)).status_code == 200
        for headers in (manager, staff):
            assert (await ctx.client.post(f"{base}/connect", headers=headers)).status_code == 403
            assert (
                await ctx.client.patch(f"{base}/settings", headers=headers, json={"active": True})
            ).status_code == 403
            assert (await ctx.client.post(f"{base}/disconnect", headers=headers)).status_code == 403
        # The sandbox test token is the platform's, not a tenant's.
        assert (await ctx.client.post(f"{base}/connect/sandbox-token", headers=owner)).status_code == 403
        assert (await ctx.client.post(f"{base}/connect", headers=owner)).status_code == 200

        await connect(ctx, rid)
        order_id = await place_order(rid)
        await ctx.work(2)
        pos = f"/v1/restaurants/{rid}/orders/{order_id}/pos"
        assert (await ctx.client.get(pos, headers=staff)).status_code == 200
        reprint = await ctx.client.post(f"{pos}/reprint", headers=staff, json={"reason": "ticket fell in the fryer"})
        assert reprint.status_code == 200
        _, operations, _ = await load_link(rid, order_id)
        assert operations[-1].actor.startswith("api_key:")
        resolve = {"resolution": "dismiss", "reason": "handled at the counter"}
        for headers in (manager, staff):
            assert (await ctx.client.post(f"{pos}/resolve", headers=headers, json=resolve)).status_code == 403
        assert (await ctx.client.post(f"{pos}/resolve", headers=owner, json=resolve)).status_code == 200
        whoami = (await ctx.client.get("/v1/auth/whoami", headers=owner)).json()
        assert {"integrations:read", "integrations:manage"} <= set(whoami["permissions"])


# --- Tokens ------------------------------------------------------------------------------------


async def test_rejected_access_token_is_refreshed_once_and_the_request_retried() -> None:
    async with clover_app() as ctx:
        _, rid = await new_restaurant(ctx.client)
        assert (await _oauth_connect(ctx, rid)).status_code == 200
        connection = await load_connection(rid)
        old = dict(ctx.secrets.values[connection.credentials_secret_ref])

        ctx.fake.expire_access_tokens()
        merchants = await asyncio.gather(*[ctx.service.get_merchant(connection) for _ in range(5)])
        assert all(m["id"] == ctx.fake.merchant_id for m in merchants)
        assert ctx.fake.count("POST", "/oauth/v2/refresh") == 1  # five callers, one refresh

        connection = await load_connection(rid)
        new = ctx.secrets.values[connection.credentials_secret_ref]
        assert new["access_token"] != old["access_token"] and new["refresh_token"] != old["refresh_token"]
        assert connection.token_version == 2 and connection.status == "pending_setup"
        refresh_body = next(body for _, path, body in ctx.fake.bodies if path == "/oauth/v2/refresh")
        assert refresh_body == {"client_id": APP_ID, "refresh_token": old["refresh_token"]}


async def test_used_refresh_token_is_recovered_and_a_dead_one_asks_for_reauthorization() -> None:
    async with clover_app() as ctx:
        _, rid = await new_restaurant(ctx.client)
        assert (await _oauth_connect(ctx, rid)).status_code == 200
        connection = await load_connection(rid)
        stored = dict(ctx.secrets.values[connection.credentials_secret_ref])

        # The refresh worked on Clover's side but its answer never reached us.
        ctx.fake.script("POST", "/oauth/v2/refresh", "lost")
        ctx.fake.expire_access_tokens()
        with pytest.raises(Exception) as lost:
            await ctx.service.get_merchant(connection)
        assert getattr(lost.value, "code", None) == "NETWORK_TIMEOUT"
        ctx.fake.expire_access_tokens()
        assert (await ctx.service.get_merchant(connection))["id"] == ctx.fake.merchant_id
        assert ctx.fake.count("POST", "/oauth/v2/recovery") == 1
        recovery = next(body for _, path, body in ctx.fake.bodies if path == "/oauth/v2/recovery")
        assert recovery["recovery_token"] == stored["refresh_token"]

        # Now the refresh token is simply dead (revoked, or the app was removed).
        ctx.fake.expire_access_tokens()
        ctx.fake.refresh_tokens.clear()
        ctx.fake.used_refresh_tokens.clear()
        sync = await ctx.client.post(f"{_base(rid)}/sync", headers=ADMIN_HEADERS)
        assert sync.status_code == 409 and sync.json()["detail"]["error"] == "REAUTH_REQUIRED"
        status = (await ctx.client.get(_base(rid), headers=ADMIN_HEADERS)).json()
        assert status["status"] == "reauth_required" and status["missing_setup"][0] == "authorization"

        # The owner authorizes again: same restaurant, same merchant, working again.
        assert (await _oauth_connect(ctx, rid)).status_code == 200
        assert (await ctx.client.post(f"{_base(rid)}/sync", headers=ADMIN_HEADERS)).status_code == 200


# --- Menu --------------------------------------------------------------------------------------


async def test_menu_sync_mirrors_clover_and_reports_what_it_left_out() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        _, rid = await new_restaurant(ctx.client)
        await connect(ctx, rid, activate=False)
        base = _base(rid)

        types = (await ctx.client.get(f"{base}/order-types", headers=ADMIN_HEADERS)).json()
        assert {t["id"] for t in types} == {PICKUP, DINE_IN} and not any(t["selected"] for t in types)
        unknown = await ctx.client.patch(f"{base}/settings", headers=ADMIN_HEADERS, json={"order_type_id": "NOTATYPE"})
        assert unknown.status_code == 422 and unknown.json()["detail"]["error"] == "UNKNOWN_ORDER_TYPE"
        early = await ctx.client.patch(f"{base}/settings", headers=ADMIN_HEADERS, json={"active": True})
        assert early.status_code == 409 and early.json()["detail"]["missing"] == ["order_type", "menu_sync"]

        # A read-only import first: nothing appears on the menu until the owner turns the mirror on.
        synced = (await ctx.client.post(f"{base}/sync", headers=ADMIN_HEADERS)).json()
        assert synced["item_count"] == 3 and synced["mirrored"] is None
        assert {i["code"] for i in synced["issues"]} == {"ITEM_HIDDEN", "UNSUPPORTED_PRICE_TYPE"}
        assert await _menu_names(rid) == {}
        mirrored = await ctx.client.patch(f"{base}/settings", headers=ADMIN_HEADERS, json={"menu_mirror": True})
        assert mirrored.status_code == 200
        menu = await _menu_names(rid)
        assert {name: item.price_minor for name, item in menu.items()} == {
            "Classic Burger": 1200,
            "Fries": 450,
            "Iced Tea": 300,
        }
        burger = await ctx.client.get(f"/v1/restaurants/{rid}/items/{menu['Classic Burger'].id}", headers=ADMIN_HEADERS)
        groups = {g["name"]: g for g in burger.json()["option_groups"]}
        assert (groups["Doneness"]["min_select"], groups["Doneness"]["max_select"]) == (1, 1)
        assert {o["name"]: o["price_delta_minor"] for o in groups["Extras"]["options"]} == {"Bacon": 200, "Cheese": 100}

        # Clover changes: a price, an item removed, an item sold out. No POST/PUT ever goes to Clover.
        fake.items[0]["price"] = 1350
        fake.items[1]["deleted"] = True
        fake.items[2]["available"] = False
        again = (await ctx.client.post(f"{base}/sync", headers=ADMIN_HEADERS)).json()
        assert again["version"] == 2 and again["mirrored"] == {"created": 0, "updated": 2, "archived": 1}
        menu = await _menu_names(rid)
        assert menu["Classic Burger"].price_minor == 1350 and menu["Fries"].is_archived
        assert menu["Iced Tea"].is_available is False
        assert all(m == "GET" for m, path in fake.requests if "/v3/" in path)

        health = (await ctx.client.get(f"{base}/menu", headers=ADMIN_HEADERS)).json()
        assert health["version"] == 2 and health["clover_item_count"] == 2 and health["stale"] is False


async def test_failed_sync_keeps_the_last_good_menu() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        _, rid = await new_restaurant(ctx.client)
        await connect(ctx, rid)
        before = {name: item.price_minor for name, item in (await _menu_names(rid)).items()}

        fake.items[0]["price"] = 9999
        fake.script("GET", "/modifier_groups", *[httpx.Response(500)] * 3)  # fails after items were read
        failed = await ctx.client.post(f"{_base(rid)}/sync", headers=ADMIN_HEADERS)
        assert failed.status_code == 502 and failed.json()["detail"]["error"] == "PROVIDER_ERROR"
        status = (await ctx.client.get(_base(rid), headers=ADMIN_HEADERS)).json()
        assert status["menu_sync_status"] == "failed" and status["menu_version"] == 1
        assert status["last_error_code"] == "PROVIDER_ERROR" and status["status"] == "active"
        assert {name: item.price_minor for name, item in (await _menu_names(rid)).items()} == before


async def test_existing_item_can_be_linked_to_a_clover_item() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        _, rid = await new_restaurant(ctx.client)
        menu = await ctx.client.post(f"/v1/restaurants/{rid}/menus", headers=ADMIN_HEADERS, json={"name": "Lunch"})
        assert menu.status_code == 201, menu.text
        category = await ctx.client.post(
            f"/v1/restaurants/{rid}/menus/{menu.json()['id']}/categories", headers=ADMIN_HEADERS, json={"name": "Mains"}
        )
        assert category.status_code == 201, category.text
        item = await ctx.client.post(
            f"/v1/restaurants/{rid}/items",
            headers=ADMIN_HEADERS,
            json={"category_id": category.json()["id"], "code": "M01", "name": "House Burger", "price_minor": 1100},
        )
        assert item.status_code == 201, item.text
        item_id = item.json()["id"]

        await connect(ctx, rid, activate=False)
        base = _base(rid)
        early = await ctx.client.put(
            f"{base}/menu/links", headers=ADMIN_HEADERS, json={"menu_item_id": item_id, "pos_item_id": BURGER}
        )
        assert early.status_code == 409 and early.json()["detail"]["error"] == "MENU_NOT_SYNCED"
        assert (await ctx.client.post(f"{base}/sync", headers=ADMIN_HEADERS)).status_code == 200
        health = (await ctx.client.get(f"{base}/menu", headers=ADMIN_HEADERS)).json()
        assert [i["name"] for i in health["unlinked_items"]] == ["House Burger"]

        made_up = await ctx.client.put(
            f"{base}/menu/links", headers=ADMIN_HEADERS, json={"menu_item_id": item_id, "pos_item_id": "NOSUCHITEM"}
        )
        assert made_up.status_code == 422
        linked = await ctx.client.put(
            f"{base}/menu/links", headers=ADMIN_HEADERS, json={"menu_item_id": item_id, "pos_item_id": BURGER}
        )
        assert linked.status_code == 200 and linked.json()["unlinked_items"] == []
        twice = await ctx.client.post(
            f"/v1/restaurants/{rid}/items",
            headers=ADMIN_HEADERS,
            json={"category_id": category.json()["id"], "code": "M02", "name": "Other", "price_minor": 500},
        )
        clash = await ctx.client.put(
            f"{base}/menu/links",
            headers=ADMIN_HEADERS,
            json={"menu_item_id": twice.json()["id"], "pos_item_id": BURGER},
        )
        assert clash.status_code == 409 and clash.json()["detail"]["error"] == "POS_ITEM_ALREADY_LINKED"

        # With the mirror on, the linked item takes Clover's name and price and keeps its code and category.
        assert (
            await ctx.client.patch(f"{base}/settings", headers=ADMIN_HEADERS, json={"menu_mirror": True})
        ).status_code == 200
        menu_items = await _menu_names(rid)
        assert "House Burger" not in menu_items
        burger = menu_items["Classic Burger"]
        assert str(burger.id) == item_id and burger.code == "M01" and burger.price_minor == 1200
        assert str(burger.category_id) == category.json()["id"]


# --- Disconnect --------------------------------------------------------------------------------


async def test_disconnect_erases_tokens_and_returns_the_restaurant_to_standalone() -> None:
    async with clover_app() as ctx:
        _, rid = await new_restaurant(ctx.client)
        assert (await _oauth_connect(ctx, rid)).status_code == 200
        base = _base(rid)
        patch = {"order_type_id": PICKUP, "menu_mirror": True, "create_orders": True}
        assert (await ctx.client.patch(f"{base}/settings", headers=ADMIN_HEADERS, json=patch)).status_code == 200
        assert (await ctx.client.post(f"{base}/sync", headers=ADMIN_HEADERS)).status_code == 200
        assert (
            await ctx.client.patch(f"{base}/settings", headers=ADMIN_HEADERS, json={"active": True})
        ).status_code == 200
        queued = await place_order(rid)
        connection = await load_connection(rid)
        ref = connection.credentials_secret_ref

        gone = await ctx.client.post(f"{base}/disconnect", headers=ADMIN_HEADERS)
        assert gone.status_code == 200 and gone.json()["connected"] is False
        assert gone.json()["orders_needing_attention"] == 1
        assert ctx.secrets.values[ref] == {"disconnected": True}
        connection = await load_connection(rid)
        assert connection.status == "disconnected" and connection.credentials_secret_ref is None

        requests = len(ctx.fake.requests)
        await ctx.work(2)
        assert len(ctx.fake.requests) == requests  # the worker leaves a disconnected merchant alone
        link, operations, _ = await load_link(rid, queued)
        assert operations[0].status == "cancelled" and link.action_required_reason == "CONNECTION_DISCONNECTED"
        # New orders are plain Pingora orders again; the mirrored menu stays usable.
        standalone = await place_order(rid, [("Fries", 1, [])])
        missing = await ctx.client.get(f"/v1/restaurants/{rid}/orders/{standalone}/pos", headers=ADMIN_HEADERS)
        assert missing.status_code == 404
        assert (await ctx.client.post(f"{base}/sync", headers=ADMIN_HEADERS)).status_code == 404


# --- Webhooks ----------------------------------------------------------------------------------


def _notification(fake: FakeClover, *object_ids: str, app_id: str = APP_ID) -> dict:
    events = [{"objectId": o, "type": "UPDATE", "ts": 1_800_000_000_000} for o in object_ids]
    return {"appId": app_id, "merchants": {fake.merchant_id: events}}


async def test_catalog_webhook_makes_the_worker_read_the_menu_again() -> None:
    fake = FakeClover()
    auth = {"X-Clover-Auth": WEBHOOK_AUTH}
    async with clover_app(fake) as ctx:
        _, rid = await new_restaurant(ctx.client)
        await connect(ctx, rid)
        await ctx.work(1)
        fake.items[1]["price"] = 475

        # Another app's notification, and a malformed one, change nothing.
        other = await ctx.client.post(
            "/v1/webhooks/clover", json=_notification(fake, f"I:{FRIES}", app_id="X"), headers=auth
        )
        assert other.status_code == 200 and other.json() == {"status": "ignored"}
        broken = await ctx.client.post("/v1/webhooks/clover", json={"appId": APP_ID, "merchants": []}, headers=auth)
        assert broken.status_code == 400
        huge = await ctx.client.post("/v1/webhooks/clover", content=b"x" * 300_000, headers=auth)
        assert huge.status_code == 413
        assert (await load_connection(rid)).menu_sync_requested_at is None

        ok = await ctx.client.post(
            "/v1/webhooks/clover", json=_notification(fake, f"I:{FRIES}", "IM:WHATEVER"), headers=auth
        )
        assert ok.status_code == 200
        assert (await load_connection(rid)).menu_sync_requested_at is not None
        # The notification's content is not used: the price comes from reading Clover.
        assert (await _menu_names(rid))["Fries"].price_minor == 450
        await ctx.work(1)
        assert (await _menu_names(rid))["Fries"].price_minor == 475
        connection = await load_connection(rid)
        assert connection.menu_sync_requested_at is None and connection.active_snapshot_version == 2


async def test_app_webhook_checks_the_authorization_and_flags_a_removed_app() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        _, rid = await new_restaurant(ctx.client)
        await connect(ctx, rid)
        fake.access_tokens.clear()  # the merchant uninstalled the app
        sent = await ctx.client.post(
            "/v1/webhooks/clover", json=_notification(fake, "A:" + APP_ID), headers={"X-Clover-Auth": WEBHOOK_AUTH}
        )
        assert sent.status_code == 200
        await ctx.work(1)
        connection = await load_connection(rid)
        assert connection.status == "reauth_required" and connection.verify_requested_at is None


async def test_webhook_url_verification_only_in_setup_mode() -> None:
    body = {"verificationCode": "synthetic-verification-code"}
    async with clover_app() as ctx:
        assert (await ctx.client.post("/v1/webhooks/clover", json=body)).status_code == 200
        shown = await ctx.client.get("/v1/admin/integrations/clover/webhook-verification", headers=ADMIN_HEADERS)
        assert shown.status_code == 404
    async with clover_app(clover_webhook_setup_mode=True, clover_webhook_auth_code="") as ctx:
        assert (await ctx.client.post("/v1/webhooks/clover", json=body)).status_code == 200
        anonymous = await ctx.client.get("/v1/admin/integrations/clover/webhook-verification")
        assert anonymous.status_code == 401
        shown = await ctx.client.get("/v1/admin/integrations/clover/webhook-verification", headers=ADMIN_HEADERS)
        assert shown.status_code == 200 and shown.json()["verification_code"] == "synthetic-verification-code"
        # With no auth code configured, no notification is accepted at all.
        fake_event = {"appId": APP_ID, "merchants": {}}
        assert (await ctx.client.post("/v1/webhooks/clover", json=fake_event)).status_code == 401
        assert (
            await ctx.client.post("/v1/webhooks/clover", json=fake_event, headers={"X-Clover-Auth": ""})
        ).status_code == 401


async def test_sandbox_token_connection_uses_only_the_configured_test_merchant() -> None:
    async with clover_app() as ctx:
        _, rid = await new_restaurant(ctx.client)
        status = await connect(ctx, rid, activate=False)
        assert status["merchant_id"] == ctx.fake.merchant_id and status["status"] == "pending_setup"
        connection = await load_connection(rid)
        assert connection.credentials_secret_ref == "settings:clover-sandbox-test-token" and not ctx.secrets.values
        assert TEST_TOKEN not in str(status)
        assert all(h in (None, f"Bearer {TEST_TOKEN}") for h in ctx.fake.auth_headers)
