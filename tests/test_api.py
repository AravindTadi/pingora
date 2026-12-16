"""HTTP-level tests: Twilio webhook verification and ingestion, the worker, and the admin API."""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import parse_qs

import httpx
from sqlalchemy import select
from twilio.request_validator import RequestValidator

from app.ai.fake_llm import ScriptedLLM, text_response, tool_call
from app.config import get_settings
from app.db.session import get_sessionmaker, set_tenant
from app.integrations.twilio.client import TwilioWhatsAppClient
from app.integrations.twilio.webhook import EMPTY_TWIML
from app.main import create_app
from app.models import Cart, ChannelAccount, Conversation, Message, Restaurant
from app.services import conversations

ADMIN = {"X-Admin-Api-Key": "test-admin-key"}
ACCOUNT_SID = "AC" + "0123456789abcdef" * 2
AUTH_TOKEN = "test-twilio-auth-token"
SANDBOX = "whatsapp:+14155238886"
INBOUND_PATH = "/v1/webhooks/twilio/whatsapp"
STATUS_PATH = "/v1/webhooks/twilio/status"
# The public URLs Twilio is configured with, and therefore signs (see tests/conftest.py).
INBOUND_URL = "https://pingora.test" + INBOUND_PATH
STATUS_URL = "https://pingora.test" + STATUS_PATH


async def _restaurant_id() -> uuid.UUID:
    async with get_sessionmaker()() as s:
        r = await s.scalar(select(Restaurant).where(Restaurant.slug == "maple-street-grill"))
        assert r is not None
        return r.id


def _wa_id() -> str:
    return "1512555" + str(uuid.uuid4().int)[:4]


def _sid() -> str:
    return "SM" + uuid.uuid4().hex


def _inbound(wa_id: str, message_sid: str, text: str, **extra: str) -> dict[str, str]:
    """The form fields Twilio posts for an inbound WhatsApp message."""
    return {
        "SmsMessageSid": message_sid,
        "MessageSid": message_sid,
        "AccountSid": ACCOUNT_SID,
        "From": f"whatsapp:+{wa_id}",
        "To": SANDBOX,
        "Body": text,
        "NumMedia": "0",
        "NumSegments": "1",
        "SmsStatus": "received",
        "ProfileName": "Taylor",
        "WaId": wa_id,
        "ApiVersion": "2010-04-01",
        **extra,
    }


def _status(message_sid: str, wa_id: str, status: str, **extra: str) -> dict[str, str]:
    """The form fields Twilio posts to a StatusCallback URL."""
    return {
        "MessageSid": message_sid,
        "SmsSid": message_sid,
        "AccountSid": ACCOUNT_SID,
        "From": SANDBOX,
        "To": f"whatsapp:+{wa_id}",
        "MessageStatus": status,
        "SmsStatus": status,
        "ChannelPrefix": "whatsapp",
        "ApiVersion": "2010-04-01",
        **extra,
    }


async def _post_signed(
    client: httpx.AsyncClient, path: str, url: str, fields: dict[str, str], *, token: str = AUTH_TOKEN
) -> httpx.Response:
    """POST form fields the way Twilio does, signed for the public ``url``."""
    signature = RequestValidator(token).compute_signature(url, fields)
    return await client.post(path, data=fields, headers={"X-Twilio-Signature": signature})


async def _drain(app: Any) -> list[Any]:
    """Background workers are off in tests: run every queued job by hand."""
    queue = app.state.inbound_queue
    jobs = []
    while queue._queue.qsize():
        job, _ = queue._queue.get_nowait()
        await app.state.processor.handle(job)
        jobs.append(job)
    return jobs


async def _messages(job: Any) -> list[Message]:
    async with get_sessionmaker()() as s:
        await set_tenant(s, job.tenant_id)
        rows = await s.scalars(
            select(Message).where(Message.conversation_id == job.conversation_id).order_by(Message.seq)
        )
        return list(rows)


# --- Twilio webhook: authentication -----------------------------------------------------------


async def test_rejects_bad_signature(harness) -> None:  # type: ignore[no-untyped-def]
    client, _, _, app = harness
    fields = _inbound(_wa_id(), _sid(), "hi")

    unsigned = await client.post(INBOUND_PATH, data=fields)
    assert unsigned.status_code == 403
    wrong_token = await _post_signed(client, INBOUND_PATH, INBOUND_URL, fields, token="not-the-auth-token")
    assert wrong_token.status_code == 403
    # Signed for a different URL than the one Twilio is configured with.
    wrong_url = await _post_signed(client, INBOUND_PATH, STATUS_URL, fields)
    assert wrong_url.status_code == 403
    # A valid signature over different fields: the body was changed after signing.
    signature = RequestValidator(AUTH_TOKEN).compute_signature(INBOUND_URL, fields)
    tampered = await client.post(
        INBOUND_PATH, data={**fields, "Body": "free food"}, headers={"X-Twilio-Signature": signature}
    )
    assert tampered.status_code == 403
    assert app.state.inbound_queue._queue.qsize() == 0


async def test_signature_uses_the_request_url_when_no_public_url_is_configured(harness) -> None:  # type: ignore[no-untyped-def]
    client, _, _, app = harness
    settings = get_settings().model_copy(update={"twilio_webhook_url": ""})
    app.dependency_overrides[get_settings] = lambda: settings
    fields = _inbound(_wa_id(), _sid(), "hi") | {"To": "whatsapp:+19995550000"}  # unknown number: nothing stored

    direct = await _post_signed(client, INBOUND_PATH, "http://test" + INBOUND_PATH, fields)
    assert direct.status_code == 200
    behind_proxy = await _post_signed(client, INBOUND_PATH, INBOUND_URL, fields)
    assert behind_proxy.status_code == 403  # the public URL must be configured to validate this


async def test_rejects_another_twilio_account(harness) -> None:  # type: ignore[no-untyped-def]
    client, _, _, app = harness
    fields = _inbound(_wa_id(), _sid(), "hi") | {"AccountSid": "AC" + "f" * 32}
    response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, fields)
    assert response.status_code == 403
    assert app.state.inbound_queue._queue.qsize() == 0


async def test_rejects_payload_without_required_fields(harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = harness
    fields = {"AccountSid": ACCOUNT_SID, "Body": "hi"}
    response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, fields)
    assert response.status_code == 400


async def test_meta_routes_are_not_served_with_twilio(harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = harness
    assert (await client.get("/v1/webhooks/whatsapp", params={"hub.mode": "subscribe"})).status_code == 404
    assert (await client.post("/v1/webhooks/whatsapp", json={})).status_code == 404


# --- Twilio webhook: ingestion ------------------------------------------------------------------


async def test_inbound_message_is_answered_and_deduped(harness) -> None:  # type: ignore[no-untyped-def]
    client, llm, sender, app = harness
    wa_id = _wa_id()
    llm.queue(
        tool_call("search_menu", {"tags": ["vegetarian"], "query": "burger"}),
        text_response("Our Black Bean Veggie Burger is $13.99. Want one?"),
    )
    fields = _inbound(wa_id, _sid(), "any veggie burgers?")

    for _ in range(2):  # a redelivered webhook: the second one must change nothing
        response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, fields)
        assert response.status_code == 200
        # Empty TwiML: Twilio sends nothing itself, the reply goes out through the REST API.
        assert response.headers["content-type"].startswith("text/xml")
        assert response.text == EMPTY_TWIML

    assert app.state.inbound_queue._queue.qsize() == 1
    (job,) = await _drain(app)

    assert len(sender.sent) == 1
    recipient, message = sender.sent[0]
    assert recipient == wa_id
    assert sender.senders == ["14155238886"]  # replied from the number the customer wrote to
    assert "$13.99" in message.text

    rows = await _messages(job)
    directions = [r.direction for r in rows]
    assert directions.count("in") == 1 and directions.count("out") == 1
    inbound = next(r for r in rows if r.direction == "in")
    assert inbound.channel_message_id == fields["MessageSid"]
    assert inbound.content == {"text": "any veggie burgers?", "kind": "text"}  # raw payload is not kept


async def test_two_customers_get_independent_replies(harness) -> None:  # type: ignore[no-untyped-def]
    """The first-milestone acceptance check: two customers, one Sandbox number, no crossover."""
    client, llm, sender, app = harness
    alice, bob = _wa_id(), _wa_id()
    assert alice != bob
    alice_fields = _inbound(alice, _sid(), "two classic wings please", ProfileName="Alice")
    bob_fields = _inbound(bob, _sid(), "do you have a veggie burger?", ProfileName="Bob")

    for fields in (alice_fields, bob_fields, alice_fields):  # Alice's message is delivered twice
        response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, fields)
        assert response.status_code == 200
    assert app.state.inbound_queue._queue.qsize() == 2  # the duplicate created no second job

    llm.queue(
        tool_call("add_to_cart", {"item": "A01", "quantity": 2}),
        text_response("Added two Classic Wings. Anything else?"),
    )
    llm.queue(text_response("Yes, the Black Bean Veggie Burger."))
    alice_job, bob_job = await _drain(app)

    assert alice_job.conversation_id != bob_job.conversation_id
    assert [recipient for recipient, _ in sender.sent] == [alice, bob]
    assert "Classic Wings" in sender.sent[0][1].text
    assert "Veggie Burger" in sender.sent[1][1].text

    async with get_sessionmaker()() as s:
        await set_tenant(s, alice_job.tenant_id)
        alice_conv = await s.get(Conversation, alice_job.conversation_id)
        bob_conv = await s.get(Conversation, bob_job.conversation_id)
        assert alice_conv is not None and bob_conv is not None
        assert alice_conv.customer_id != bob_conv.customer_id
        alice_cart = await s.scalar(select(Cart).where(Cart.conversation_id == alice_conv.id))
        bob_cart = await s.scalar(select(Cart).where(Cart.conversation_id == bob_conv.id))
        assert alice_cart is not None and [line["quantity"] for line in alice_cart.items] == [2]
        assert bob_cart is None or bob_cart.items == []  # Bob's cart never saw Alice's wings

    for job, text in ((alice_job, "two classic wings please"), (bob_job, "do you have a veggie burger?")):
        inbound = [r for r in await _messages(job) if r.direction == "in"]
        assert [r.content["text"] for r in inbound] == [text]


async def test_unknown_sender_number_is_acknowledged_and_dropped(harness) -> None:  # type: ignore[no-untyped-def]
    client, _, _, app = harness
    fields = _inbound(_wa_id(), _sid(), "hi") | {"To": "whatsapp:+19995550000"}
    response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, fields)
    assert response.status_code == 200 and response.text == EMPTY_TWIML
    assert app.state.inbound_queue._queue.qsize() == 0


async def test_conversation_follows_the_number_the_customer_wrote_to(harness) -> None:  # type: ignore[no-untyped-def]
    """A conversation opened on a restaurant's old sender replies from the new one."""
    client, llm, sender, app = harness
    wa_id, rid = _wa_id(), await _restaurant_id()
    old_number = "1999" + str(uuid.uuid4().int)[:7]
    async with get_sessionmaker()() as s:
        r = await s.get(Restaurant, rid)
        assert r is not None
        await set_tenant(s, r.tenant_id)
        old = ChannelAccount(tenant_id=r.tenant_id, restaurant_id=rid, channel="whatsapp", external_id=old_number)
        s.add(old)
        customer = await conversations.upsert_customer(s, r.tenant_id, wa_id=wa_id, name="Sam")
        conv = await conversations.get_or_open_conversation(
            s, tenant_id=r.tenant_id, restaurant_id=rid, customer=customer, channel="whatsapp", channel_account_id=None
        )
        await s.flush()
        conv.channel_account_id = old.id
        await s.commit()

    llm.queue(text_response("Hi again!"))
    response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, _inbound(wa_id, _sid(), "hello"))
    assert response.status_code == 200
    (job,) = await _drain(app)
    assert job.conversation_id == conv.id
    assert sender.senders == ["14155238886"]


# --- Twilio webhook: delivery reports -----------------------------------------------------------


async def test_status_callbacks_only_move_forward(harness) -> None:  # type: ignore[no-untyped-def]
    client, llm, _, app = harness
    wa_id = _wa_id()
    llm.queue(text_response("Hello! What can I get you?"))
    await _post_signed(client, INBOUND_PATH, INBOUND_URL, _inbound(wa_id, _sid(), "hi"))
    (job,) = await _drain(app)

    async def outbound() -> Message:
        return next(r for r in await _messages(job) if r.direction == "out")

    sent = await outbound()
    assert sent.delivery_status == "sent" and sent.channel_message_id

    async def report(status: str, **extra: str) -> None:
        fields = _status(sent.channel_message_id, wa_id, status, **extra)
        response = await _post_signed(client, STATUS_PATH, STATUS_URL, fields)
        assert response.status_code == 200 and response.text == EMPTY_TWIML

    await report("delivered")
    assert (await outbound()).delivery_status == "delivered"
    await report("sent")  # arrives late: must not move the message backwards
    await report("delivered")  # repeated
    assert (await outbound()).delivery_status == "delivered"
    await report("read")
    assert (await outbound()).delivery_status == "read"
    await report("undelivered", ErrorCode="63016")  # stale failure after a read receipt
    assert (await outbound()).delivery_status == "read"

    # A report for a message we never sent, and one with a bad signature, change nothing.
    unknown = await _post_signed(client, STATUS_PATH, STATUS_URL, _status(_sid(), wa_id, "delivered"))
    assert unknown.status_code == 200
    forged = await client.post(STATUS_PATH, data=_status(sent.channel_message_id, wa_id, "failed"))
    assert forged.status_code == 403
    inbound = next(r for r in await _messages(job) if r.direction == "in")
    assert inbound.delivery_status is None and (await outbound()).delivery_status == "read"


async def test_failed_delivery_is_recorded(harness) -> None:  # type: ignore[no-untyped-def]
    client, llm, _, app = harness
    wa_id = _wa_id()
    llm.queue(text_response("Hello!"))
    await _post_signed(client, INBOUND_PATH, INBOUND_URL, _inbound(wa_id, _sid(), "hi"))
    (job,) = await _drain(app)
    sent = next(r for r in await _messages(job) if r.direction == "out")

    fields = _status(sent.channel_message_id, wa_id, "undelivered", ErrorCode="63016")
    assert (await _post_signed(client, STATUS_PATH, STATUS_URL, fields)).status_code == 200
    assert next(r for r in await _messages(job) if r.direction == "out").delivery_status == "undelivered"


async def test_status_report_on_the_inbound_url_is_not_treated_as_a_message(harness) -> None:  # type: ignore[no-untyped-def]
    client, _, _, app = harness
    fields = _status(_sid(), _wa_id(), "delivered")
    response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, fields)
    assert response.status_code == 200
    assert app.state.inbound_queue._queue.qsize() == 0


# --- Twilio end to end: signed webhook in, REST send out, delivery report back ------------------


async def test_round_trip_through_the_real_twilio_client(engine_ready: None) -> None:
    """Everything but Twilio itself: its API is a mock transport that records each request."""
    api_calls: list[dict[str, str]] = []

    def twilio_api(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/2010-04-01/Accounts/{ACCOUNT_SID}/Messages.json"
        assert request.headers["authorization"] == httpx.BasicAuth(ACCOUNT_SID, AUTH_TOKEN)._auth_header
        api_calls.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        return httpx.Response(201, json={"sid": f"SMreply{len(api_calls):026d}", "status": "queued"})

    settings = get_settings().model_copy(update={"whatsapp_send_enabled": True})
    llm = ScriptedLLM()
    twilio_client = TwilioWhatsAppClient(settings, http=httpx.AsyncClient(transport=httpx.MockTransport(twilio_api)))
    app = create_app(settings, llm=llm, sender=twilio_client)
    alice, bob = _wa_id(), _wa_id()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        for wa_id, text in ((alice, "hi, are you open?"), (bob, "what desserts do you have?")):
            response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, _inbound(wa_id, _sid(), text))
            assert response.status_code == 200 and response.text == EMPTY_TWIML
        llm.queue(text_response("Yes, we are open until 10 pm."))
        llm.queue(text_response("Brownie, cheesecake and apple pie."))
        alice_job, bob_job = await _drain(app)

        # Each customer got their own reply, from the Sandbox number, through the REST API.
        assert api_calls == [
            {
                "From": SANDBOX,
                "To": f"whatsapp:+{alice}",
                "Body": "Yes, we are open until 10 pm.",
                "StatusCallback": STATUS_URL,
            },
            {
                "From": SANDBOX,
                "To": f"whatsapp:+{bob}",
                "Body": "Brownie, cheesecake and apple pie.",
                "StatusCallback": STATUS_URL,
            },
        ]
        # The SID Twilio returned is stored, so its delivery report finds the message.
        reply = next(r for r in await _messages(bob_job) if r.direction == "out")
        assert reply.channel_message_id == f"SMreply{2:026d}" and reply.delivery_status == "sent"
        delivered = _status(reply.channel_message_id, bob, "delivered")
        assert (await _post_signed(client, STATUS_PATH, STATUS_URL, delivered)).status_code == 200
        assert next(r for r in await _messages(bob_job) if r.direction == "out").delivery_status == "delivered"
        assert next(r for r in await _messages(alice_job) if r.direction == "out").delivery_status == "sent"


# --- Twilio webhook: connectivity test ----------------------------------------------------------


async def test_connectivity_test_replies_inline_and_stores_nothing(harness) -> None:  # type: ignore[no-untyped-def]
    client, _, sender, app = harness
    settings = get_settings().model_copy(
        update={"twilio_connectivity_test_reply": "Pingora is connected <ok> & signed"}
    )
    app.dependency_overrides[get_settings] = lambda: settings

    forged = await client.post(INBOUND_PATH, data=_inbound(_wa_id(), _sid(), "ping"))
    assert forged.status_code == 403  # the test reply still needs a valid signature

    response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, _inbound(_wa_id(), _sid(), "ping"))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/xml")
    assert "<Message>Pingora is connected &lt;ok&gt; &amp; signed</Message>" in response.text
    assert app.state.inbound_queue._queue.qsize() == 0 and sender.sent == []


# --- Admin API ----------------------------------------------------------------------------------


async def test_channel_sender_is_stored_as_digits(harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = harness
    rid = await _restaurant_id()
    number = "1888" + str(uuid.uuid4().int)[:7]
    created = await client.post(
        f"/v1/restaurants/{rid}/channels", headers=ADMIN, json={"external_id": f"whatsapp:+{number}"}
    )
    assert created.status_code == 201, created.text
    assert created.json()["external_id"] == number
    again = await client.post(f"/v1/restaurants/{rid}/channels", headers=ADMIN, json={"external_id": f"+{number}"})
    assert again.status_code == 409
    invalid = await client.post(f"/v1/restaurants/{rid}/channels", headers=ADMIN, json={"external_id": "not-a-number"})
    assert invalid.status_code == 422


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
