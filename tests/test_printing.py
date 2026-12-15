"""Receipt printing: auto jobs on order placement, the claim/result queue, reprints, receipts
and tenant isolation, through the HTTP API against real Postgres."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker, set_tenant
from app.main import create_app
from app.models import Conversation, Order, PrintJob, PrintStation, Restaurant
from app.services import cart as cart_service
from app.services import catalog, conversations, orders, printing
from tests.conftest import CHICAGO, OPEN_NOW

ADMIN = {"X-Admin-Api-Key": "test-admin-key"}


@pytest_asyncio.fixture
async def client(engine_ready: None) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=ADMIN) as c:
            yield c


@pytest_asyncio.fixture
async def rid(engine_ready: None) -> AsyncIterator[uuid.UUID]:
    """The seeded restaurant, with no print stations before or after the test."""

    async def _clear() -> uuid.UUID:
        async with get_sessionmaker()() as s:
            r = await s.scalar(select(Restaurant).where(Restaurant.slug == "maple-street-grill"))
            assert r is not None
            await set_tenant(s, r.tenant_id)
            await s.execute(delete(PrintStation).where(PrintStation.restaurant_id == r.id))
            await s.commit()
            return r.id

    yield await _clear()
    await _clear()


async def _station(client: httpx.AsyncClient, rid: uuid.UUID, name: str = "Front counter", **patch: object) -> str:
    created = await client.post(f"/v1/restaurants/{rid}/print-stations", json={"name": name})
    assert created.status_code == 201, created.text
    station_id: str = created.json()["id"]
    if patch:
        patched = await client.patch(f"/v1/restaurants/{rid}/print-stations/{station_id}", json=patch)
        assert patched.status_code == 200, patched.text
    return station_id


async def _place_order(rid: uuid.UUID) -> tuple[uuid.UUID, str]:
    """Place and commit an order the way the AI does. Returns (order id, customer phone)."""
    wa_id = "1512555" + str(uuid.uuid4().int)[:4]
    async with get_sessionmaker()() as s:
        r = await s.get(Restaurant, rid)
        assert r is not None
        await set_tenant(s, r.tenant_id)
        restaurant = await catalog.get_restaurant(s, rid)
        customer = await conversations.upsert_customer(s, r.tenant_id, wa_id=wa_id, name="Priya")
        conv = await conversations.get_or_open_conversation(
            s, tenant_id=r.tenant_id, restaurant_id=rid, customer=customer, channel="whatsapp", channel_account_id=None
        )
        cart = await cart_service.get_or_create_cart(s, conv)
        await cart_service.add_item(
            s,
            restaurant,
            cart,
            item_ref="B02",
            quantity=2,
            options=["Medium Rare", "Onion Rings", "Bacon"],
            special_instructions="No pickles",
        )
        await cart_service.add_item(s, restaurant, cart, item_ref="R02", options=["Unsweet"])
        cart_service.set_pickup(restaurant, cart, pickup_time="7:00 pm", customer_name="Priya", now=OPEN_NOW)
        order = await orders.place_order_from_cart(s, restaurant, conv, cart, now=OPEN_NOW)
        await s.commit()
        return order.id, f"+{wa_id}"


async def _claim(client: httpx.AsyncClient, rid: uuid.UUID, station_id: str, **body: object) -> list[dict]:
    response = await client.post(f"/v1/restaurants/{rid}/print-stations/{station_id}/claim", json=body)
    assert response.status_code == 200, response.text
    jobs: list[dict] = response.json()
    return jobs


async def test_station_crud(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    base = f"/v1/restaurants/{rid}/print-stations"
    assert (await client.get(base)).json() == []

    created = await client.post(base, json={"name": "Kitchen"})
    assert created.status_code == 201, created.text
    station = created.json()
    assert station["name"] == "Kitchen"
    assert station["enabled"] is True and station["auto_print"] is True
    assert station["paper_width_mm"] == 80 and station["last_seen_at"] is None
    assert set(station) == {"id", "name", "enabled", "auto_print", "paper_width_mm", "last_seen_at", "created_at"}

    assert (await client.post(base, json={"name": ""})).status_code == 422
    assert (await client.post(base, json={"name": "x" * 81})).status_code == 422
    assert (await client.post(base, json={"name": "Bar", "paper_width_mm": 72})).status_code == 422

    patched = await client.patch(
        f"{base}/{station['id']}", json={"name": "Pass", "paper_width_mm": 58, "auto_print": False}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "Pass" and patched.json()["paper_width_mm"] == 58
    assert patched.json()["auto_print"] is False and patched.json()["enabled"] is True

    assert [s["id"] for s in (await client.get(base)).json()] == [station["id"]]
    assert (await client.delete(f"{base}/{station['id']}")).status_code == 204
    assert (await client.get(base)).json() == []
    assert (await client.delete(f"{base}/{station['id']}")).status_code == 404
    assert (await client.patch(f"{base}/{uuid.uuid4()}", json={"name": "x"})).status_code == 404


async def test_printing_requires_admin_key(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    response = await client.get(f"/v1/restaurants/{rid}/print-stations", headers={"X-Admin-Api-Key": "wrong"})
    assert response.status_code == 401


async def test_new_order_creates_one_job_per_auto_station(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    front = await _station(client, rid, "Front")
    kitchen = await _station(client, rid, "Kitchen")
    disabled = await _station(client, rid, "Old tablet", enabled=False)
    manual = await _station(client, rid, "Office", auto_print=False)

    order_id, _ = await _place_order(rid)

    jobs = (await client.get(f"/v1/restaurants/{rid}/print-jobs", params={"order_id": str(order_id)})).json()
    assert sorted(j["station_id"] for j in jobs) == sorted([front, kitchen])
    assert disabled not in {j["station_id"] for j in jobs} and manual not in {j["station_id"] for j in jobs}
    for job in jobs:
        assert job["reason"] == "new_order" and job["status"] == "pending"
        assert job["attempts"] == 0 and job["last_error"] is None and job["printed_at"] is None
        assert job["receipt"] is None  # lists never carry the receipt


async def test_repeated_placement_does_not_duplicate_jobs(
    session: AsyncSession, restaurant: Restaurant, conversation: Conversation, rid: uuid.UUID
) -> None:
    station = await printing.create_station(session, restaurant, name="Front")
    cart = await cart_service.get_or_create_cart(session, conversation)
    await cart_service.add_item(session, restaurant, cart, item_ref="T02")
    cart_service.set_pickup(restaurant, cart, pickup_time="asap", customer_name="Jordan", now=OPEN_NOW)
    snapshot = list(cart.items)
    first = await orders.place_order_from_cart(session, restaurant, conversation, cart, now=OPEN_NOW)
    # The same placement executing twice (see test_placing_is_idempotent).
    cart.items = snapshot
    cart.pickup_time_set = True
    cart.generation -= 1
    second = await orders.place_order_from_cart(session, restaurant, conversation, cart, now=OPEN_NOW)
    assert first.id == second.id

    jobs = list(await session.scalars(select(PrintJob).where(PrintJob.order_id == first.id)))
    assert len(jobs) == 1
    assert jobs[0].station_id == station.id
    assert jobs[0].dedupe_key == f"order:{first.id}:station:{station.id}"
    assert jobs[0].order_number == first.order_number


async def test_claim_returns_receipt_then_nothing(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    station_id = await _station(client, rid)
    order_id, phone = await _place_order(rid)

    jobs = await _claim(client, rid, station_id)
    assert len(jobs) == 1
    job = jobs[0]
    assert job["order_id"] == str(order_id) and job["station_id"] == station_id
    assert job["status"] == "claimed" and job["reason"] == "new_order"

    receipt = job["receipt"]
    assert receipt["restaurant"]["name"] == "Maple Street Grill"
    assert "2208 Maple Street" in receipt["restaurant"]["address"]
    assert receipt["restaurant"]["phone"] == "+1 512-555-0142"
    assert receipt["order_id"] == str(order_id) and receipt["order_number"] == job["order_number"]
    assert receipt["customer_name"] == "Priya"
    assert receipt["customer_phone"] == phone
    assert receipt["fulfillment_type"] == "pickup"
    assert receipt["pickup_at_local"] == "Dec 9, 7:00 PM"
    placed = datetime.fromisoformat(receipt["placed_at"]).astimezone(CHICAGO)
    assert receipt["placed_at_local"] == f"{placed:%b} {placed.day}, " + placed.strftime("%I:%M %p").lstrip("0")
    assert re.fullmatch(r"[A-Z][a-z]{2} \d{1,2}, \d{1,2}:\d{2} [AP]M", receipt["placed_at_local"])

    burger, tea = receipt["items"]
    assert burger["quantity"] == 2 and burger["name"] == "Bacon BBQ Burger"
    assert burger["unit_price_minor"] == 2049 and burger["line_total_minor"] == 4098
    assert burger["special_instructions"] == "No pickles"
    assert {"group", "option", "price_delta_minor"} == set(burger["options"][0])
    assert {o["option"]: o["price_delta_minor"] for o in burger["options"]} == {
        "Medium Rare": 0,
        "Onion Rings": 200,
        "Bacon": 250,
    }
    assert tea["quantity"] == 1 and tea["special_instructions"] is None
    assert [o["option"] for o in tea["options"]] == ["Unsweet", "Regular"]

    assert receipt["currency"] == "USD"
    assert receipt["subtotal_minor"] == 4098 + 299
    assert receipt["tax_minor"] == (4397 * 825 + 5000) // 10000
    assert receipt["total_minor"] == receipt["subtotal_minor"] + receipt["tax_minor"] + receipt["fees_minor"]
    assert receipt["payment_status"] == "unpaid" and receipt["payment_method"] == "pay_at_pickup"
    assert receipt["is_reprint"] is False

    # Claimed jobs are not handed out again while the claim is fresh.
    assert await _claim(client, rid, station_id) == []

    stations = (await client.get(f"/v1/restaurants/{rid}/print-stations")).json()
    assert stations[0]["last_seen_at"] is not None


async def test_expired_claim_is_claimable_again(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    station_id = await _station(client, rid)
    await _place_order(rid)
    (job,) = await _claim(client, rid, station_id)

    async def _age_claim(seconds: int) -> None:
        async with get_sessionmaker()() as s:
            r = await s.get(Restaurant, rid)
            assert r is not None
            await set_tenant(s, r.tenant_id)
            await s.execute(
                update(PrintJob)
                .where(PrintJob.id == uuid.UUID(job["id"]))
                .values(claimed_at=datetime.now(UTC) - timedelta(seconds=seconds))
            )
            await s.commit()

    await _age_claim(100)
    assert await _claim(client, rid, station_id) == []
    await _age_claim(121)
    (again,) = await _claim(client, rid, station_id)
    assert again["id"] == job["id"] and again["status"] == "claimed" and again["receipt"] is not None


async def test_claim_limit_order_and_disabled_station(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    station_id = await _station(client, rid)
    first, _ = await _place_order(rid)
    second, _ = await _place_order(rid)
    third, _ = await _place_order(rid)

    await client.patch(f"/v1/restaurants/{rid}/print-stations/{station_id}", json={"enabled": False})
    assert await _claim(client, rid, station_id) == []
    await client.patch(f"/v1/restaurants/{rid}/print-stations/{station_id}", json={"enabled": True})

    assert [j["order_id"] for j in await _claim(client, rid, station_id, limit=2)] == [str(first), str(second)]
    assert [j["order_id"] for j in await _claim(client, rid, station_id)] == [str(third)]

    base = f"/v1/restaurants/{rid}/print-stations"
    assert (await client.post(f"{base}/{station_id}/claim", json={"limit": 11})).status_code == 422
    assert (await client.post(f"{base}/{uuid.uuid4()}/claim", json={})).status_code == 404
    # A body is optional.
    assert (await client.post(f"{base}/{station_id}/claim")).status_code == 200


async def test_result_ok_marks_printed(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    station_id = await _station(client, rid)
    other_station = await _station(client, rid, "Kitchen", auto_print=False)
    await _place_order(rid)
    (job,) = await _claim(client, rid, station_id)
    url = f"/v1/restaurants/{rid}/print-jobs/{job['id']}/result"

    wrong = await client.post(url, json={"station_id": other_station, "ok": True})
    assert wrong.status_code == 404
    missing = await client.post(
        f"/v1/restaurants/{rid}/print-jobs/{uuid.uuid4()}/result", json={"station_id": station_id, "ok": True}
    )
    assert missing.status_code == 404
    assert (await client.post(url, json={"station_id": station_id, "ok": False, "error": "x" * 501})).status_code == 422

    done = await client.post(url, json={"station_id": station_id, "ok": True})
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "printed" and done.json()["printed_at"] is not None
    assert done.json()["attempts"] == 0

    # A late or repeated report on a printed job changes nothing.
    late = await client.post(url, json={"station_id": station_id, "ok": False, "error": "Printer is off"})
    assert late.status_code == 200
    assert late.json()["status"] == "printed" and late.json()["attempts"] == 0 and late.json()["last_error"] is None
    assert late.json()["printed_at"] == done.json()["printed_at"]
    assert await _claim(client, rid, station_id) == []


async def test_failed_result_retries_until_attempt_limit(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    station_id = await _station(client, rid)
    await _place_order(rid)

    for attempt in range(1, 6):
        (job,) = await _claim(client, rid, station_id)
        failed = await client.post(
            f"/v1/restaurants/{rid}/print-jobs/{job['id']}/result",
            json={"station_id": station_id, "ok": False, "error": "Printer is out of paper"},
        )
        assert failed.status_code == 200, failed.text
        body = failed.json()
        assert body["attempts"] == attempt and body["last_error"] == "Printer is out of paper"
        assert body["status"] == ("pending" if attempt < 5 else "failed")
        assert body["printed_at"] is None

    assert await _claim(client, rid, station_id) == []


async def test_repeated_failure_report_counts_once(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    station_id = await _station(client, rid)
    await _place_order(rid)
    (job,) = await _claim(client, rid, station_id)
    url = f"/v1/restaurants/{rid}/print-jobs/{job['id']}/result"
    report = {"station_id": station_id, "ok": False, "error": "Printer is off"}

    first = await client.post(url, json=report)
    assert first.json()["attempts"] == 1 and first.json()["status"] == "pending"
    # The tablet sends the same report again after a timeout.
    again = await client.post(url, json={**report, "error": "Something else"})
    assert again.status_code == 200, again.text
    assert again.json()["attempts"] == 1 and again.json()["status"] == "pending"
    assert again.json()["last_error"] == "Printer is off"

    # The receipt did print: a late success report still counts.
    done = await client.post(url, json={"station_id": station_id, "ok": True})
    assert done.json()["status"] == "printed" and done.json()["attempts"] == 1


async def test_old_auto_jobs_expire_instead_of_printing(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    station_id = await _station(client, rid)
    old_order, _ = await _place_order(rid)
    reprinted = await client.post(f"/v1/restaurants/{rid}/orders/{old_order}/print", json={"station_id": station_id})
    assert reprinted.status_code == 201, reprinted.text

    async def _age_jobs(age: timedelta) -> None:
        async with get_sessionmaker()() as s:
            r = await s.get(Restaurant, rid)
            assert r is not None
            await set_tenant(s, r.tenant_id)
            await s.execute(
                update(PrintJob).where(PrintJob.order_id == old_order).values(created_at=datetime.now(UTC) - age)
            )
            await s.commit()

    await _age_jobs(printing.AUTO_PRINT_MAX_AGE + timedelta(minutes=1))
    fresh_order, _ = await _place_order(rid)

    claimed = await _claim(client, rid, station_id)
    # The staff-requested reprint still prints, however old; the stale automatic job does not.
    assert [(j["order_id"], j["reason"]) for j in claimed] == [
        (str(old_order), "reprint"),
        (str(fresh_order), "new_order"),
    ]
    listed = (await client.get(f"/v1/restaurants/{rid}/print-jobs", params={"order_id": str(old_order)})).json()
    (expired,) = [j for j in listed if j["reason"] == "new_order"]
    assert expired["status"] == "failed" and expired["last_error"] == "Expired before printing"
    assert expired["printed_at"] is None


async def test_station_delete_waits_for_order_placing_its_jobs(
    client: httpx.AsyncClient, rid: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    order_id, _ = await _place_order(rid)  # placed before the station exists, so it has no job yet
    station_id = uuid.UUID(await _station(client, rid))
    build_job = printing._job

    class Paused(Exception):
        pass

    def _pause(*args: object) -> PrintJob:
        raise Paused

    async with get_sessionmaker()() as placing, get_sessionmaker()() as deleting:
        r = await placing.get(Restaurant, rid)
        assert r is not None
        await set_tenant(placing, r.tenant_id)
        order = await placing.get(Order, order_id)
        assert order is not None
        # Stop the order's transaction after it has read the stations, before it inserts jobs.
        monkeypatch.setattr(printing, "_job", _pause)
        with pytest.raises(Paused):
            await printing.enqueue_for_new_order(placing, order)

        await set_tenant(deleting, r.tenant_id)
        await deleting.execute(text("SET LOCAL lock_timeout = '300ms'"))
        with pytest.raises(DBAPIError, match="lock timeout"):
            await deleting.execute(delete(PrintStation).where(PrintStation.id == station_id))
        await deleting.rollback()

        monkeypatch.setattr(printing, "_job", build_job)
        (job,) = await printing.enqueue_for_new_order(placing, order)
        await placing.commit()
        assert job.station_id == station_id

    listed = (await client.get(f"/v1/restaurants/{rid}/print-jobs", params={"order_id": str(order_id)})).json()
    assert [j["status"] for j in listed] == ["pending"]


async def test_reprint(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    front = await _station(client, rid, "Front")
    office = await _station(client, rid, "Office", auto_print=False)
    disabled = await _station(client, rid, "Old tablet", enabled=False)
    order_id, _ = await _place_order(rid)
    (auto_job,) = await _claim(client, rid, front)
    url = f"/v1/restaurants/{rid}/orders/{order_id}/print"

    one = await client.post(url, json={"station_id": office})
    assert one.status_code == 201, one.text
    (job,) = one.json()
    assert job["station_id"] == office and job["reason"] == "reprint" and job["status"] == "pending"
    assert job["order_id"] == str(order_id) and job["receipt"] is None

    everywhere = await client.post(url)
    assert everywhere.status_code == 201, everywhere.text
    assert sorted(j["station_id"] for j in everywhere.json()) == sorted([front, office])

    (front_reprint,) = await _claim(client, rid, front)
    assert front_reprint["id"] != auto_job["id"]
    assert front_reprint["reason"] == "reprint" and front_reprint["receipt"]["is_reprint"] is True
    assert len(await _claim(client, rid, office)) == 2

    assert (await client.post(url, json={"station_id": str(uuid.uuid4())})).status_code == 404
    assert (await client.post(url, json={"station_id": disabled})).status_code == 409
    missing_order = await client.post(f"/v1/restaurants/{rid}/orders/{uuid.uuid4()}/print", json={})
    assert missing_order.status_code == 404

    history = (await client.get(f"/v1/restaurants/{rid}/print-jobs", params={"order_id": str(order_id)})).json()
    assert len(history) == 4
    assert [j["created_at"] for j in history] == sorted((j["created_at"] for j in history), reverse=True)
    assert len((await client.get(f"/v1/restaurants/{rid}/print-jobs", params={"limit": 2})).json()) == 2
    assert (await client.get(f"/v1/restaurants/{rid}/print-jobs", params={"limit": 201})).status_code == 422


async def test_reprint_without_station_is_409(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    order_id, _ = await _place_order(rid)
    assert (await client.get(f"/v1/restaurants/{rid}/print-jobs", params={"order_id": str(order_id)})).json() == []

    none = await client.post(f"/v1/restaurants/{rid}/orders/{order_id}/print", json={})
    assert none.status_code == 409
    assert none.json()["detail"]["code"] == "NO_PRINT_STATION"
    assert none.json()["detail"]["error"] == "NO_PRINT_STATION"

    await _station(client, rid, "Old tablet", enabled=False)
    only_disabled = await client.post(f"/v1/restaurants/{rid}/orders/{order_id}/print", json={})
    assert only_disabled.status_code == 409


async def test_deleting_a_station_deletes_its_jobs(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    station_id = await _station(client, rid)
    order_id, _ = await _place_order(rid)
    params = {"order_id": str(order_id)}
    assert len((await client.get(f"/v1/restaurants/{rid}/print-jobs", params=params)).json()) == 1
    assert (await client.delete(f"/v1/restaurants/{rid}/print-stations/{station_id}")).status_code == 204
    assert (await client.get(f"/v1/restaurants/{rid}/print-jobs", params=params)).json() == []


async def test_receipt_endpoint_and_order_customer_phone(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    order_id, phone = await _place_order(rid)

    response = await client.get(f"/v1/restaurants/{rid}/orders/{order_id}/receipt")
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt["order_id"] == str(order_id)
    assert receipt["customer_name"] == "Priya" and receipt["customer_phone"] == phone
    assert [i["name"] for i in receipt["items"]] == ["Bacon BBQ Burger", "Fresh Brewed Iced Tea"]
    assert receipt["is_reprint"] is False and receipt["payment_status"] == "unpaid"
    assert (await client.get(f"/v1/restaurants/{rid}/orders/{uuid.uuid4()}/receipt")).status_code == 404

    order = await client.get(f"/v1/restaurants/{rid}/orders/{order_id}")
    assert order.status_code == 200, order.text
    assert order.json()["customer_phone"] == phone

    accepted = await client.post(
        f"/v1/restaurants/{rid}/orders/{order_id}/transitions",
        json={"to": "confirmed", "version": order.json()["version"], "eta_minutes": 15},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["customer_phone"] == phone


async def test_other_tenant_cannot_see_stations_or_jobs(client: httpx.AsyncClient, rid: uuid.UUID) -> None:
    station_id = await _station(client, rid)
    order_id, _ = await _place_order(rid)
    (job,) = await _claim(client, rid, station_id)

    tenant = (await client.post("/v1/admin/tenants", json={"name": "Other Co"})).json()
    other = await client.post(
        "/v1/restaurants",
        json={"tenant_id": tenant["id"], "name": "Other Place", "slug": f"other-{uuid.uuid4().hex[:12]}"},
    )
    assert other.status_code == 201, other.text
    other_rid = other.json()["id"]
    other_station = await _station(client, other_rid, "Their printer")

    # Through the other tenant's restaurant, ours do not exist.
    base = f"/v1/restaurants/{other_rid}"
    assert [s["id"] for s in (await client.get(f"{base}/print-stations")).json()] == [other_station]
    assert (await client.get(f"{base}/print-jobs")).json() == []
    assert (await client.patch(f"{base}/print-stations/{station_id}", json={"name": "x"})).status_code == 404
    assert (await client.post(f"{base}/print-stations/{station_id}/claim", json={})).status_code == 404
    assert (await client.delete(f"{base}/print-stations/{station_id}")).status_code == 404
    for sid in (station_id, other_station):
        stolen = await client.post(f"{base}/print-jobs/{job['id']}/result", json={"station_id": sid, "ok": True})
        assert stolen.status_code == 404
    assert (await client.post(f"{base}/orders/{order_id}/print", json={})).status_code == 404
    assert (await client.get(f"{base}/orders/{order_id}/receipt")).status_code == 404

    # And theirs do not exist through ours.
    ours = f"/v1/restaurants/{rid}"
    assert (await client.post(f"{ours}/print-stations/{other_station}/claim", json={})).status_code == 404
    assert (await client.post(f"{ours}/orders/{order_id}/print", json={"station_id": other_station})).status_code == 404
    still = (await client.get(f"{ours}/print-jobs", params={"order_id": str(order_id)})).json()
    assert [j["status"] for j in still] == ["claimed"]

    # Row-level security backs this up even without a WHERE clause.
    count = text("SELECT (SELECT count(*) FROM print_station), (SELECT count(*) FROM print_job)")
    async with get_sessionmaker()() as s:
        assert tuple((await s.execute(count)).one()) == (0, 0)
    async with get_sessionmaker()() as s:
        await set_tenant(s, uuid.UUID(tenant["id"]))
        assert tuple((await s.execute(count)).one()) == (1, 0)
        assert await s.scalar(select(func.count()).select_from(PrintJob)) == 0

    assert (await client.delete(f"{base}/print-stations/{other_station}")).status_code == 204
