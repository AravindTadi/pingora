"""Tenant API keys and role-based access: a key reaches its own tenant only, and inside it
only what its role allows."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, text, update

from app.db.session import get_sessionmaker, set_tenant
from app.models import ApiKey, Role, Tenant, TenantStatus
from app.services import access
from app.services.access import ROLE_PERMISSIONS, Permission, Principal
from tests.conftest import ADMIN_HEADERS, MultiTenantHarness, create_tenant, new_number


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _key(
    client: httpx.AsyncClient, tenant_id: str, role: str, *, headers: dict[str, str] | None = None, **body: object
) -> dict[str, str]:
    """Create a key (as the platform operator unless ``headers`` says otherwise) and return the answer."""
    response = await client.post(
        f"/v1/tenants/{tenant_id}/api-keys",
        headers=headers or ADMIN_HEADERS,
        json={"name": f"{role} key", "role": role, **body},
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


# --- Authentication ----------------------------------------------------------------------------


async def test_requests_without_valid_credentials_are_rejected(tenants: MultiTenantHarness) -> None:
    client = tenants.client
    tenant_id, restaurant_id = await create_tenant(client, "Bistro B")
    owner = await _key(client, tenant_id, "owner")
    url = f"/v1/restaurants/{restaurant_id}"

    assert (await client.get(url)).status_code == 401
    assert (await client.get(url, headers={"X-Admin-Api-Key": "wrong"})).status_code == 401
    assert (await client.get(url, headers={"X-Admin-Api-Key": ""})).status_code == 401
    # A wrong platform key is not rescued by a valid tenant key in the same request.
    both = {"X-Admin-Api-Key": "wrong", **_bearer(owner["token"])}
    assert (await client.get(url, headers=both)).status_code == 401
    for bad in (
        "Bearer",
        "Bearer not-a-key",
        "Basic " + owner["token"],
        f"Bearer pgr_{uuid.UUID(tenant_id).hex}_wrong-secret",
        f"Bearer pgr_{uuid.uuid4().hex}_{owner['token'].rsplit('_', 1)[-1]}",  # right secret, another tenant
        "Bearer " + owner["token"][:-1],
        "Bearer test-admin-key",  # the platform key is not a bearer token
    ):
        response = await client.get(url, headers={"Authorization": bad})
        assert response.status_code == 401, bad
    assert (await client.get(url, headers=_bearer(owner["token"]))).status_code == 200
    assert (await client.get(url, headers=ADMIN_HEADERS)).status_code == 200


async def test_only_a_hash_of_the_key_is_stored(tenants: MultiTenantHarness) -> None:
    client = tenants.client
    tenant_id, _ = await create_tenant(client, "Bistro B")
    created = await _key(client, tenant_id, "manager")
    token = created["token"]
    assert token.startswith(f"pgr_{uuid.UUID(tenant_id).hex}_") and len(token) > 70

    async with get_sessionmaker()() as s:
        await set_tenant(s, uuid.UUID(tenant_id))
        row = await s.get(ApiKey, uuid.UUID(created["id"]))
        assert row is not None
        assert row.key_hash == access.hash_key(token) and token not in row.key_hash
    listed = (await client.get(f"/v1/tenants/{tenant_id}/api-keys", headers=ADMIN_HEADERS)).json()
    assert [k["id"] for k in listed] == [created["id"]]
    assert all("token" not in k and "key_hash" not in k for k in listed)


async def test_revoked_expired_and_suspended_keys_stop_working(tenants: MultiTenantHarness) -> None:
    client = tenants.client
    tenant_id, restaurant_id = await create_tenant(client, "Bistro B")
    url = f"/v1/restaurants/{restaurant_id}"
    revoked = await _key(client, tenant_id, "staff")
    expiring = await _key(client, tenant_id, "staff", expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
    lasting = await _key(client, tenant_id, "staff")
    for key in (revoked, expiring, lasting):
        assert (await client.get(url, headers=_bearer(key["token"]))).status_code == 200

    gone = await client.delete(f"/v1/tenants/{tenant_id}/api-keys/{revoked['id']}", headers=ADMIN_HEADERS)
    assert gone.status_code == 204
    assert (await client.get(url, headers=_bearer(revoked["token"]))).status_code == 401
    # Revoking twice is harmless; the key stays listed, marked as revoked.
    again = await client.delete(f"/v1/tenants/{tenant_id}/api-keys/{revoked['id']}", headers=ADMIN_HEADERS)
    assert again.status_code == 204
    listed = (await client.get(f"/v1/tenants/{tenant_id}/api-keys", headers=ADMIN_HEADERS)).json()
    assert next(k for k in listed if k["id"] == revoked["id"])["revoked_at"] is not None
    assert next(k for k in listed if k["id"] == lasting["id"])["last_used_at"] is not None

    async with get_sessionmaker()() as s:
        await set_tenant(s, uuid.UUID(tenant_id))
        past = datetime.now(UTC) - timedelta(seconds=1)
        await s.execute(update(ApiKey).where(ApiKey.id == uuid.UUID(expiring["id"])).values(expires_at=past))
        await s.commit()
    assert (await client.get(url, headers=_bearer(expiring["token"]))).status_code == 401

    in_the_past = await client.post(
        f"/v1/tenants/{tenant_id}/api-keys",
        headers=ADMIN_HEADERS,
        json={"name": "late", "role": "staff", "expires_at": "2020-01-01T00:00:00Z"},
    )
    assert in_the_past.status_code == 422

    assert (await client.get(url, headers=_bearer(lasting["token"]))).status_code == 200
    async with get_sessionmaker()() as s:
        await s.execute(
            update(Tenant).where(Tenant.id == uuid.UUID(tenant_id)).values(status=TenantStatus.SUSPENDED.value)
        )
        await s.commit()
    assert (await client.get(url, headers=_bearer(lasting["token"]))).status_code == 401


# --- Tenant isolation --------------------------------------------------------------------------


async def test_a_tenant_key_cannot_reach_another_tenant(tenants: MultiTenantHarness) -> None:
    client = tenants.client
    bistro_tenant, bistro_restaurant = await create_tenant(client, "Bistro B")
    cafe_tenant, cafe_restaurant = await create_tenant(client, "Cafe C")
    bistro_owner = _bearer((await _key(client, bistro_tenant, "owner"))["token"])
    cafe_key = await _key(client, cafe_tenant, "owner")

    # Another tenant's restaurant looks exactly like one that does not exist, on every kind of route.
    missing = f"/v1/restaurants/{uuid.uuid4()}"
    for base in (f"/v1/restaurants/{cafe_restaurant}", missing):
        for method, path in (
            ("GET", ""),
            ("PATCH", ""),
            ("GET", "/menu"),
            ("GET", "/orders"),
            ("GET", "/conversations"),
            ("GET", "/channels"),
            ("GET", "/print-stations"),
            ("POST", "/pause"),
        ):
            response = await client.request(method, base + path, headers=bistro_owner, json={"minutes": 5})
            assert response.status_code == 404, (method, path)
            assert response.json() == {"detail": "Restaurant not found"}

    # Its API keys cannot be listed, created or revoked.
    keys_url = f"/v1/tenants/{cafe_tenant}/api-keys"
    assert (await client.get(keys_url, headers=bistro_owner)).status_code == 404
    forged = await client.post(keys_url, headers=bistro_owner, json={"name": "x", "role": "owner"})
    assert forged.status_code == 404
    assert (await client.delete(f"{keys_url}/{cafe_key['id']}", headers=bistro_owner)).status_code == 404
    # Nor through its own tenant's URL with the other tenant's key id.
    own_url = f"/v1/tenants/{bistro_tenant}/api-keys/{cafe_key['id']}"
    assert (await client.delete(own_url, headers=bistro_owner)).status_code == 404
    assert (
        await client.get(f"/v1/restaurants/{cafe_restaurant}", headers=_bearer(cafe_key["token"]))
    ).status_code == 200

    # The restaurant list shows a tenant key its own restaurants only.
    listed = (await client.get("/v1/restaurants", headers=bistro_owner)).json()
    assert [r["id"] for r in listed] == [bistro_restaurant]
    everything = (await client.get("/v1/restaurants", headers=ADMIN_HEADERS)).json()
    assert {bistro_restaurant, cafe_restaurant} < {r["id"] for r in everything}


async def test_api_keys_are_under_row_level_security(tenants: MultiTenantHarness) -> None:
    client = tenants.client
    bistro_tenant, _ = await create_tenant(client, "Bistro B")
    cafe_tenant, _ = await create_tenant(client, "Cafe C")
    bistro_key = await _key(client, bistro_tenant, "owner")

    async with get_sessionmaker()() as s:
        # No tenant: no keys. Another tenant: no keys, even without a tenant filter in the query.
        assert list(await s.scalars(select(ApiKey))) == []
        await set_tenant(s, uuid.UUID(cafe_tenant))
        assert await s.scalar(select(ApiKey).where(ApiKey.id == uuid.UUID(bistro_key["id"]))) is None
        with pytest.raises(Exception, match="row-level security"):
            await s.execute(
                text(
                    "INSERT INTO api_key (id, tenant_id, name, role, key_hash) "
                    "VALUES (gen_random_uuid(), :t, 'planted', 'owner', :h)"
                ),
                {"t": bistro_tenant, "h": uuid.uuid4().hex},
            )
        await s.rollback()
    # A key that names another tenant is looked up inside that tenant, where it does not exist.
    secret = bistro_key["token"].rsplit("_", 1)[-1]
    async with get_sessionmaker()() as s:
        assert await access.authenticate_key(s, f"pgr_{uuid.UUID(cafe_tenant).hex}_{secret}") is None
        principal = await access.authenticate_key(s, bistro_key["token"])
        assert principal == Principal(
            is_platform=False,
            tenant_id=uuid.UUID(bistro_tenant),
            role=Role.OWNER,
            restaurant_id=None,
            key_id=uuid.UUID(bistro_key["id"]),
        )


async def test_a_key_limited_to_one_restaurant(tenants: MultiTenantHarness) -> None:
    client = tenants.client
    tenant_id, first = await create_tenant(client, "Bistro B")
    second = (
        await client.post(
            "/v1/restaurants",
            headers=ADMIN_HEADERS,
            json={"tenant_id": tenant_id, "name": "Bistro B Uptown", "slug": f"t-{uuid.uuid4().hex[:12]}"},
        )
    ).json()["id"]
    _, foreign = await create_tenant(client, "Cafe C")

    tablet = _bearer((await _key(client, tenant_id, "staff", restaurant_id=first))["token"])
    assert (await client.get(f"/v1/restaurants/{first}/orders", headers=tablet)).status_code == 200
    assert (await client.get(f"/v1/restaurants/{second}/orders", headers=tablet)).status_code == 404
    assert [r["id"] for r in (await client.get("/v1/restaurants", headers=tablet)).json()] == [first]

    # A key can only be limited to a restaurant of its own tenant.
    wrong = await client.post(
        f"/v1/tenants/{tenant_id}/api-keys",
        headers=ADMIN_HEADERS,
        json={"name": "x", "role": "staff", "restaurant_id": foreign},
    )
    assert wrong.status_code == 422
    # An owner key limited to one restaurant does not manage the tenant's keys.
    local_owner = _bearer((await _key(client, tenant_id, "owner", restaurant_id=first))["token"])
    assert (await client.get(f"/v1/tenants/{tenant_id}/api-keys", headers=local_owner)).status_code == 403
    assert (await client.patch(f"/v1/restaurants/{first}", headers=local_owner, json={})).status_code == 200


# --- Roles -------------------------------------------------------------------------------------


async def test_roles_limit_what_a_key_can_do(tenants: MultiTenantHarness) -> None:
    client = tenants.client
    tenant_id, rid = await create_tenant(client, "Bistro B")
    keys = {role: _bearer((await _key(client, tenant_id, role))["token"]) for role in ("owner", "manager", "staff")}
    base = f"/v1/restaurants/{rid}"
    menu_id = (await client.post(f"{base}/menus", headers=ADMIN_HEADERS, json={"name": "Dinner"})).json()["id"]

    # (method, path, body, roles that may)
    everyone, managers, owners, nobody = {"owner", "manager", "staff"}, {"owner", "manager"}, {"owner"}, set()
    checks: list[tuple[str, str, dict[str, object] | None, set[str]]] = [
        ("GET", base, None, everyone),
        ("GET", f"{base}/menu", None, everyone),
        ("GET", f"{base}/orders", None, everyone),
        ("GET", f"{base}/conversations", None, everyone),
        ("GET", f"{base}/print-stations", None, everyone),
        ("GET", f"{base}/print-jobs", None, everyone),
        ("PATCH", base, {"prep_time_minutes": 25}, managers),
        ("PUT", f"{base}/hours", [], managers),
        ("POST", f"{base}/pause", {"minutes": 0}, managers),
        ("PATCH", f"{base}/menus/{menu_id}", {"name": "Dinner"}, managers),
        ("POST", f"{base}/menus/{menu_id}/categories", {"name": "Mains"}, managers),
        ("POST", f"{base}/print-stations", {"name": "Kitchen"}, managers),
        ("GET", f"{base}/channels", None, managers),
        ("GET", f"/v1/tenants/{tenant_id}/api-keys", None, owners),
        ("POST", f"/v1/tenants/{tenant_id}/api-keys", {"name": "new", "role": "staff"}, owners),
        # Platform operations: no tenant role is enough.
        ("POST", f"{base}/channels", {"external_id": f"+{new_number()}"}, nobody),
        (
            "POST",
            f"{base}/channels/whatsapp/onboard",
            {"phone_number": f"+{new_number()}", "waba_id": "123456789", "display_name": "Bistro B"},
            nobody,
        ),
        ("GET", "/v1/admin/tenants", None, nobody),
        ("POST", "/v1/admin/tenants", {"name": "Mine"}, nobody),
        ("POST", "/v1/restaurants", {"tenant_id": tenant_id, "name": "More", "slug": "more-of-mine"}, nobody),
    ]
    for method, path, body, allowed in checks:
        for role, headers in keys.items():
            response = await client.request(method, path, headers=headers, json=body)
            if role in allowed:
                assert response.status_code < 300, (method, path, role, response.text)
            else:
                assert response.status_code == 403, (method, path, role, response.text)


async def test_staff_can_run_the_kitchen_but_not_change_the_menu(tenants: MultiTenantHarness) -> None:
    client = tenants.client
    tenant_id, rid = await create_tenant(client, "Bistro B")
    staff = _bearer((await _key(client, tenant_id, "staff", restaurant_id=rid))["token"])
    manager = _bearer((await _key(client, tenant_id, "manager"))["token"])
    base = f"/v1/restaurants/{rid}"

    menu = (await client.post(f"{base}/menus", headers=manager, json={"name": "Dinner"})).json()
    category = (
        await client.post(f"{base}/menus/{menu['id']}/categories", headers=manager, json={"name": "Mains"})
    ).json()
    item_body = {"category_id": category["id"], "code": "S01", "name": "Soup", "price_minor": 700}
    assert (await client.post(f"{base}/items", headers=staff, json=item_body)).status_code == 403
    item = await client.post(f"{base}/items", headers=manager, json=item_body)
    assert item.status_code == 201, item.text
    item_url = f"{base}/items/{item.json()['id']}"

    assert (await client.patch(item_url, headers=staff, json={"price_minor": 1})).status_code == 403
    assert (await client.delete(item_url, headers=staff)).status_code == 403
    # "86" an item is a kitchen job.
    sold_out = await client.patch(f"{item_url}/availability", headers=staff, json={"is_available": False})
    assert sold_out.status_code == 200 and sold_out.json()["is_available"] is False

    station = (await client.post(f"{base}/print-stations", headers=manager, json={"name": "Kitchen"})).json()
    station_url = f"{base}/print-stations/{station['id']}"
    assert (await client.post(f"{station_url}/claim", headers=staff)).status_code == 200  # the tablet's job
    assert (await client.patch(station_url, headers=staff, json={"name": "Mine"})).status_code == 403
    assert (await client.delete(station_url, headers=staff)).status_code == 403
    assert (await client.delete(station_url, headers=manager)).status_code == 204


async def test_owner_manages_keys_and_cannot_be_impersonated_by_lower_roles(tenants: MultiTenantHarness) -> None:
    client = tenants.client
    tenant_id, _ = await create_tenant(client, "Bistro B")
    owner = _bearer((await _key(client, tenant_id, "owner"))["token"])
    manager = _bearer((await _key(client, tenant_id, "manager"))["token"])

    # A manager cannot mint itself an owner key.
    escalation = await client.post(
        f"/v1/tenants/{tenant_id}/api-keys", headers=manager, json={"name": "me", "role": "owner"}
    )
    assert escalation.status_code == 403
    unknown_role = await client.post(
        f"/v1/tenants/{tenant_id}/api-keys", headers=owner, json={"name": "me", "role": "platform"}
    )
    assert unknown_role.status_code == 422

    tablet = await _key(client, tenant_id, "staff", headers=owner)
    assert tablet["role"] == "staff" and tablet["tenant_id"] == tenant_id
    assert (await client.delete(f"/v1/tenants/{tenant_id}/api-keys/{tablet['id']}", headers=owner)).status_code == 204
    missing = await client.delete(f"/v1/tenants/{tenant_id}/api-keys/{uuid.uuid4()}", headers=owner)
    assert missing.status_code == 404


async def test_whoami_reports_the_callers_permissions(tenants: MultiTenantHarness) -> None:
    client = tenants.client
    tenant_id, rid = await create_tenant(client, "Bistro B")
    staff = await _key(client, tenant_id, "staff", restaurant_id=rid)

    me = (await client.get("/v1/auth/whoami", headers=_bearer(staff["token"]))).json()
    assert me["kind"] == "tenant" and me["role"] == "staff"
    assert me["tenant_id"] == tenant_id and me["restaurant_id"] == rid
    assert me["permissions"] == sorted(p.value for p in ROLE_PERMISSIONS[Role.STAFF])

    platform = (await client.get("/v1/auth/whoami", headers=ADMIN_HEADERS)).json()
    assert platform["kind"] == "platform" and platform["tenant_id"] is None
    assert platform["permissions"] == sorted(p.value for p in Permission)
    assert (await client.get("/v1/auth/whoami")).status_code == 401


# --- The permission table itself ---------------------------------------------------------------


def test_each_role_contains_the_one_below_it() -> None:
    staff, manager, owner = (ROLE_PERMISSIONS[r] for r in (Role.STAFF, Role.MANAGER, Role.OWNER))
    assert staff < manager < owner
    # Connecting a sender binds provider credentials to a tenant: never a tenant's own decision.
    assert all(Permission.CHANNELS_MANAGE not in permissions for permissions in ROLE_PERMISSIONS.values())
    assert Permission.MENU_WRITE not in staff and Permission.RESTAURANT_WRITE not in staff
    assert Permission.API_KEYS_MANAGE in owner and Permission.API_KEYS_MANAGE not in manager
    assert access.PLATFORM.allows(Permission.CHANNELS_MANAGE)


def test_principal_reach() -> None:
    tenant, other, restaurant = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    owner = Principal(is_platform=False, tenant_id=tenant, role=Role.OWNER)
    assert owner.can_reach_tenant(tenant) and not owner.can_reach_tenant(other)
    assert access.PLATFORM.can_reach_tenant(other)
    limited = Principal(is_platform=False, tenant_id=tenant, role=Role.OWNER, restaurant_id=restaurant)
    assert limited.allows(Permission.MENU_WRITE) and not limited.allows(Permission.API_KEYS_MANAGE)
    assert not Principal(is_platform=False, tenant_id=tenant).allows(Permission.RESTAURANT_READ)  # no role, no access


def test_key_format() -> None:
    tenant = uuid.uuid4()
    token = access.new_key(tenant)
    assert access.tenant_of_key(token) == tenant
    assert access.new_key(tenant) != token
    for malformed in (
        "",
        "pgr",
        f"pgr_{tenant.hex}",
        f"pgr_{tenant.hex}_",
        f"key_{tenant.hex}_secret",
        "pgr_zz_secret",
    ):
        assert access.tenant_of_key(malformed) is None
