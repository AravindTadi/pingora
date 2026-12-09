"""HTTP-level tests: webhook verification and ingestion, the worker, and the admin API."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest_asyncio
from sqlalchemy import select

from app.ai.fake_llm import ScriptedLLM, text_response, tool_call
from app.channels.types import OutboundMessage, SendResult
from app.db.session import get_sessionmaker, set_tenant
from app.main import create_app
from app.models import Conversation, Message, Restaurant

ADMIN = {"X-Admin-Api-Key": "test-admin-key"}
PHONE_NUMBER_ID = "111222333444555"


class RecordingSender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, OutboundMessage]] = []
        self.read: list[str] = []

    async def send(self, *, account_external_id: str, recipient_id: str, message: OutboundMessage) -> SendResult:
        self.sent.append((recipient_id, message))
        return SendResult(channel_message_id=f"wamid.out.{len(self.sent)}", ok=True)

    async def mark_read(self, *, account_external_id: str, channel_message_id: str) -> None:
        self.read.append(channel_message_id)


@pytest_asyncio.fixture
async def harness(engine_ready: None) -> AsyncIterator[tuple[httpx.AsyncClient, ScriptedLLM, RecordingSender, object]]:
    llm, sender = ScriptedLLM(), RecordingSender()
    app = create_app(llm=llm, sender=sender)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, llm, sender, app


async def _restaurant_id() -> uuid.UUID:
    async with get_sessionmaker()() as s:
        r = await s.scalar(select(Restaurant).where(Restaurant.slug == "maple-street-grill"))
        assert r is not None
        return r.id


def _signed(body: dict) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(body).encode()
    sig = "sha256=" + hmac.new(b"test-app-secret", raw, hashlib.sha256).hexdigest()
    return raw, {"X-Hub-Signature-256": sig, "Content-Type": "application/json"}


def _inbound(wa_id: str, message_id: str, text: str) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "15125550142", "phone_number_id": PHONE_NUMBER_ID},
                            "contacts": [{"wa_id": wa_id, "profile": {"name": "Taylor"}}],
                            "messages": [
                                {
                                    "from": wa_id,
                                    "id": message_id,
                                    "timestamp": "1765300000",
                                    "type": "text",
                                    "text": {"body": text},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


async def test_verify_handshake(harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = harness
    ok = await client.get(
        "/v1/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "test-verify-token", "hub.challenge": "12345"},
    )
    assert ok.status_code == 200 and ok.text == "12345"
    bad = await client.get(
        "/v1/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "12345"}
    )
    assert bad.status_code == 403


async def test_rejects_bad_signature(harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = harness
    raw, headers = _signed(_inbound("15125550111", "wamid.sig", "hi"))
    headers["X-Hub-Signature-256"] = "sha256=" + "0" * 64
    response = await client.post("/v1/webhooks/whatsapp", content=raw, headers=headers)
    assert response.status_code == 401


async def test_inbound_message_is_answered_and_deduped(harness) -> None:  # type: ignore[no-untyped-def]
    client, llm, sender, app = harness
    wa_id = "1512555" + str(uuid.uuid4().int)[:4]
    llm.queue(
        tool_call("search_menu", {"tags": ["vegetarian"], "query": "burger"}),
        text_response("Our Black Bean Veggie Burger is $13.99. Want one?"),
    )
    raw, headers = _signed(_inbound(wa_id, f"wamid.{uuid.uuid4().hex}", "any veggie burgers?"))

    for _ in range(2):  # Meta retries: the second delivery must be ignored
        response = await client.post("/v1/webhooks/whatsapp", content=raw, headers=headers)
        assert response.status_code == 200

    # Background workers are off in tests; drain the queue by hand.
    queue = app.state.inbound_queue
    assert queue._queue.qsize() == 1
    job, _ = queue._queue.get_nowait()
    await app.state.processor.handle(job)

    assert len(sender.sent) == 1
    recipient, message = sender.sent[0]
    assert recipient == wa_id
    assert "$13.99" in message.text

    async with get_sessionmaker()() as s:
        await set_tenant(s, job.tenant_id)
        conversation = await s.get(Conversation, job.conversation_id)
        rows = list(await s.scalars(select(Message).where(Message.conversation_id == conversation.id)))
        directions = sorted(r.direction for r in rows)
        assert directions.count("in") == 1 and directions.count("out") == 1


async def test_admin_api_requires_key(harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = harness
    rid = await _restaurant_id()
    assert (await client.get(f"/v1/restaurants/{rid}")).status_code == 401


async def test_admin_menu_crud_and_availability(harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = harness
    rid = await _restaurant_id()
    menu = (await client.get(f"/v1/restaurants/{rid}/menu", headers=ADMIN)).json()
    burgers = next(c for c in menu[0]["categories"] if c["name"] == "Burgers")

    created = await client.post(
        f"/v1/restaurants/{rid}/items",
        headers=ADMIN,
        json={
            "category_id": burgers["id"],
            "code": "B99",
            "name": "Patty Melt",
            "price_minor": 1499,
            "description": "Rye, Swiss, grilled onions.",
            "option_groups": [
                {
                    "name": "Doneness",
                    "min_select": 1,
                    "max_select": 1,
                    "options": [{"name": "Medium", "is_default": True}, {"name": "Well Done"}],
                }
            ],
        },
    )
    assert created.status_code == 201, created.text
    item = created.json()
    assert item["option_groups"][0]["options"][0]["name"] == "Medium"

    sold_out = await client.patch(
        f"/v1/restaurants/{rid}/items/{item['id']}/availability", headers=ADMIN, json={"is_available": False}
    )
    assert sold_out.json()["is_available"] is False

    updated = await client.patch(f"/v1/restaurants/{rid}/items/{item['id']}", headers=ADMIN, json={"price_minor": 1549})
    assert updated.json()["price_minor"] == 1549

    dup = await client.post(
        f"/v1/restaurants/{rid}/items",
        headers=ADMIN,
        json={"category_id": burgers["id"], "code": "B99", "name": "Dup", "price_minor": 100},
    )
    assert dup.status_code == 409

    assert (await client.delete(f"/v1/restaurants/{rid}/items/{item['id']}", headers=ADMIN)).status_code == 204


async def test_restaurant_settings_and_pause(harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = harness
    rid = await _restaurant_id()
    r = (await client.patch(f"/v1/restaurants/{rid}", headers=ADMIN, json={"prep_time_minutes": 25})).json()
    assert r["prep_time_minutes"] == 25 and len(r["hours"]) == 7
    paused = (await client.post(f"/v1/restaurants/{rid}/pause", headers=ADMIN, json={"minutes": 15})).json()
    assert paused["paused_until"] is not None
    resumed = (await client.post(f"/v1/restaurants/{rid}/pause", headers=ADMIN, json={"minutes": 0})).json()
    assert resumed["paused_until"] is None
    await client.patch(f"/v1/restaurants/{rid}", headers=ADMIN, json={"prep_time_minutes": 20})


async def test_order_transition_endpoint(harness) -> None:  # type: ignore[no-untyped-def]
    from app.services import cart as cart_service
    from app.services import catalog, conversations, orders
    from tests.conftest import OPEN_NOW

    client, *_ = harness
    rid = await _restaurant_id()
    async with get_sessionmaker()() as s:
        r = await s.get(Restaurant, rid)
        await set_tenant(s, r.tenant_id)
        restaurant = await catalog.get_restaurant(s, rid)
        customer = await conversations.upsert_customer(s, r.tenant_id, wa_id="15125559876", name="Alex")
        conv = await conversations.get_or_open_conversation(
            s, tenant_id=r.tenant_id, restaurant_id=rid, customer=customer, channel="whatsapp", channel_account_id=None
        )
        cart = await cart_service.get_or_create_cart(s, conv)
        await cart_service.add_item(s, restaurant, cart, item_ref="A05")
        cart_service.set_pickup(restaurant, cart, pickup_time="asap", customer_name="Alex", now=OPEN_NOW)
        order = await orders.place_order_from_cart(s, restaurant, conv, cart, now=OPEN_NOW)
        await s.commit()
        order_id, version = order.id, order.version

    board = (await client.get(f"/v1/restaurants/{rid}/orders", headers=ADMIN, params={"status": "placed"})).json()
    assert any(o["id"] == str(order_id) for o in board)

    accepted = await client.post(
        f"/v1/restaurants/{rid}/orders/{order_id}/transitions",
        headers=ADMIN,
        json={"to": "confirmed", "version": version, "eta_minutes": 15},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "confirmed"

    stale = await client.post(
        f"/v1/restaurants/{rid}/orders/{order_id}/transitions", headers=ADMIN, json={"to": "ready", "version": version}
    )
    assert stale.status_code == 409

    invalid = await client.post(
        f"/v1/restaurants/{rid}/orders/{order_id}/transitions",
        headers=ADMIN,
        json={"to": "completed", "version": accepted.json()["version"]},
    )
    assert invalid.status_code == 409
    assert invalid.json()["detail"]["error"] == "INVALID_TRANSITION"
