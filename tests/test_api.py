"""HTTP-level tests: Twilio webhook verification and ingestion, the worker, and the admin API."""

from __future__ import annotations

import json
import uuid
from typing import Any
from urllib.parse import parse_qs

import httpx
from sqlalchemy import delete, select
from twilio.request_validator import RequestValidator

from app.ai.fake_llm import ScriptedLLM, text_response, tool_call
from app.config import get_settings
from app.db.session import get_sessionmaker, set_tenant
from app.integrations.twilio.client import TwilioWhatsAppClient
from app.integrations.twilio.webhook import EMPTY_TWIML
from app.main import create_app
from app.models import Cart, ChannelAccount, Conversation, Message, Restaurant
from app.services import conversations
from tests.conftest import new_wa_id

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
    return new_wa_id()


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


async def _disconnect(external_id: str) -> None:
    """Remove a sender a test connected, so the sample restaurant keeps exactly one."""
    async with get_sessionmaker()() as s:
        await s.execute(delete(ChannelAccount).where(ChannelAccount.external_id == external_id))
        await s.commit()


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


async def test_placeholder_credentials_reject_every_webhook(harness) -> None:  # type: ignore[no-untyped-def]
    """The example SID is public, so a request "signed" for it must not get in."""
    client, _, _, app = harness
    placeholder_sid = "ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
    settings = get_settings().model_copy(update={"twilio_account_sid": placeholder_sid})
    app.dependency_overrides[get_settings] = lambda: settings
    fields = _inbound(_wa_id(), _sid(), "hi") | {"AccountSid": placeholder_sid}

    response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, fields)  # a valid signature for these settings
    assert response.status_code == 403
    assert app.state.inbound_queue._queue.qsize() == 0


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

    try:
        llm.queue(text_response("Hi again!"))
        response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, _inbound(wa_id, _sid(), "hello"))
        assert response.status_code == 200
        (job,) = await _drain(app)
        assert job.conversation_id == conv.id
        assert sender.senders == ["14155238886"]
    finally:
        await _disconnect(old_number)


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
    assert (await outbound()).delivery_status == "read"
    # A report that names the customer's own message is not a delivery report for it.
    inbound = next(r for r in await _messages(job) if r.direction == "in")
    echoed = _status(inbound.channel_message_id, wa_id, "delivered")
    assert (await _post_signed(client, STATUS_PATH, STATUS_URL, echoed)).status_code == 200
    assert next(r for r in await _messages(job) if r.direction == "in").delivery_status is None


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
    try:
        assert created.json()["external_id"] == number
        again = await client.post(f"/v1/restaurants/{rid}/channels", headers=ADMIN, json={"external_id": f"+{number}"})
        assert again.status_code == 409
    finally:
        await _disconnect(number)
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


# --- Menu editing: option groups, categories, deletes ---------------------------------------


async def _create_item(client: httpx.AsyncClient, rid: uuid.UUID, category_id: str | None = None) -> dict:
    """A committed item with a required "Size" group and an optional "Extras" group."""
    if category_id is None:
        menu = (await client.get(f"/v1/restaurants/{rid}/menu", headers=ADMIN)).json()
        category_id = next(c for c in menu[0]["categories"] if c["name"] == "Burgers")["id"]
    created = await client.post(
        f"/v1/restaurants/{rid}/items",
        headers=ADMIN,
        json={
            "category_id": category_id,
            "code": "T" + uuid.uuid4().hex[:8].upper(),
            "name": f"Test Melt {uuid.uuid4().hex[:6]}",
            "price_minor": 1000,
            "option_groups": [
                {
                    "name": "Size",
                    "min_select": 1,
                    "max_select": 1,
                    "options": [{"name": "Regular", "is_default": True}, {"name": "Large", "price_delta_minor": 200}],
                },
                {
                    "name": "Extras",
                    "min_select": 0,
                    "max_select": 3,
                    "options": [
                        {"name": "Cheese", "price_delta_minor": 100},
                        {"name": "Bacon", "price_delta_minor": 250},
                    ],
                },
            ],
        },
    )
    assert created.status_code == 201, created.text
    return created.json()


def _groups_payload(item: dict, *, with_ids: bool) -> list[dict]:
    """The item's option groups as a dashboard re-sends them on save."""
    drop = set() if with_ids else {"id"}
    return [
        {
            **{k: v for k, v in group.items() if k not in drop | {"options"}},
            "options": [{k: v for k, v in opt.items() if k not in drop} for opt in group["options"]],
        }
        for group in item["option_groups"]
    ]


def _option_ids(item: dict) -> dict[str, str]:
    return {opt["name"]: opt["id"] for group in item["option_groups"] for opt in group["options"]}


def _forget_menu(session) -> None:  # type: ignore[no-untyped-def]
    """Make a long-lived test session re-read menu rows that the API changed meanwhile."""
    from app.models import MenuItem, MenuItemOption, MenuItemOptionGroup

    for obj in list(session.identity_map.values()):
        if isinstance(obj, MenuItem | MenuItemOptionGroup | MenuItemOption):
            session.expire(obj)


async def test_item_save_keeps_option_ids_so_open_carts_survive(harness, session, restaurant, conversation) -> None:  # type: ignore[no-untyped-def]
    from app.services import cart as cart_service
    from app.services import orders
    from tests.conftest import OPEN_NOW

    client, *_ = harness
    rid = restaurant.id
    item = await _create_item(client, rid)
    url = f"/v1/restaurants/{rid}/items/{item['id']}"
    cart = await cart_service.get_or_create_cart(session, conversation)
    await cart_service.add_item(session, restaurant, cart, item_ref=item["code"], options=["Large", "Bacon"])
    cart_service.set_pickup(restaurant, cart, pickup_time="7:00 pm", customer_name="Jordan", now=OPEN_NOW)

    price_only = await client.patch(url, headers=ADMIN, json={"price_minor": 1100})
    assert price_only.status_code == 200, price_only.text
    assert _option_ids(price_only.json()) == _option_ids(item)

    # The dashboard sends every group back on each save, with or without their ids.
    for with_ids in (False, True):
        resent = await client.patch(
            url,
            headers=ADMIN,
            json={"price_minor": 1200, "option_groups": _groups_payload(item, with_ids=with_ids)},
        )
        assert resent.status_code == 200, resent.text
        saved = resent.json()
        assert _option_ids(saved) == _option_ids(item)
        assert [g["id"] for g in saved["option_groups"]] == [g["id"] for g in item["option_groups"]]
        assert [[o["name"] for o in g["options"]] for g in saved["option_groups"]] == [
            ["Regular", "Large"],
            ["Cheese", "Bacon"],
        ]

    _forget_menu(session)
    quote = await cart_service.quote(session, restaurant, cart)
    assert quote.issues == []
    assert quote.lines[0].unit_price_minor == 1200 + 200 + 250
    order = await orders.place_order_from_cart(session, restaurant, conversation, cart, now=OPEN_NOW)
    assert order.status == "placed"
    await client.delete(url, headers=ADMIN)


async def test_item_save_reconciles_option_groups(harness, session, restaurant, conversation) -> None:  # type: ignore[no-untyped-def]
    import pytest

    from app.services import cart as cart_service
    from app.services import orders
    from app.services.errors import ValidationFailed
    from tests.conftest import OPEN_NOW

    client, *_ = harness
    rid = restaurant.id
    item = await _create_item(client, rid)
    url = f"/v1/restaurants/{rid}/items/{item['id']}"
    ids = _option_ids(item)
    cart = await cart_service.get_or_create_cart(session, conversation)
    await cart_service.add_item(session, restaurant, cart, item_ref=item["code"], options=["Large", "Cheese"])
    cart_service.set_pickup(restaurant, cart, pickup_time="7:00 pm", customer_name="Jordan", now=OPEN_NOW)

    size, extras = _groups_payload(item, with_ids=True)
    # Rename and re-price "Large" (matched by id); "Bacon" is matched by name, ignoring case
    # and spaces; "Cheese" is dropped; "Avocado" is new and goes first.
    size["options"][1].update(name="Extra Large", price_delta_minor=300)
    extras["options"] = [
        {"name": "Avocado", "price_delta_minor": 150},
        {"name": "  BACON ", "price_delta_minor": 275},
    ]
    del extras["id"]
    extras["name"] = "extras"
    saved = await client.patch(url, headers=ADMIN, json={"option_groups": [size, extras]})
    assert saved.status_code == 200, saved.text
    body = saved.json()

    assert [g["id"] for g in body["option_groups"]] == [g["id"] for g in item["option_groups"]]
    assert body["option_groups"][1]["name"] == "extras"
    after = _option_ids(body)
    assert after["Extra Large"] == ids["Large"]
    assert after["Regular"] == ids["Regular"]
    assert after["  BACON "] == ids["Bacon"]
    assert ids["Cheese"] not in after.values()
    assert after["Avocado"] not in ids.values()
    assert [o["name"] for o in body["option_groups"][1]["options"]] == ["Avocado", "  BACON "]
    large = body["option_groups"][0]["options"][1]
    assert (large["name"], large["price_delta_minor"]) == ("Extra Large", 300)
    # What was saved is what a later read returns, in the same order.
    assert (await client.get(url, headers=ADMIN)).json() == body

    # The cart held "Cheese", which really is gone: that is reported, not silently dropped.
    _forget_menu(session)
    quote = await cart_service.quote(session, restaurant, cart)
    assert quote.issues == [f"Line L1: An option on {item['name']} is no longer offered"]
    assert [o.option for o in quote.lines[0].options] == ["Extra Large"]
    with pytest.raises(ValidationFailed) as exc:
        await orders.place_order_from_cart(session, restaurant, conversation, cart, now=OPEN_NOW)
    assert exc.value.code == "CART_INVALID"

    # An empty list still removes every group.
    cleared = await client.patch(url, headers=ADMIN, json={"option_groups": []})
    assert cleared.json()["option_groups"] == []
    await client.delete(url, headers=ADMIN)


async def _menu_and_category(client: httpx.AsyncClient, rid: uuid.UUID) -> tuple[dict, dict]:
    menu = await client.post(
        f"/v1/restaurants/{rid}/menus", headers=ADMIN, json={"name": f"Specials {uuid.uuid4().hex[:6]}"}
    )
    assert menu.status_code == 201, menu.text
    category = await client.post(
        f"/v1/restaurants/{rid}/menus/{menu.json()['id']}/categories", headers=ADMIN, json={"name": "Tonight"}
    )
    assert category.status_code == 201, category.text
    return menu.json(), category.json()


async def test_update_category_that_has_items_with_options(harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = harness
    rid = await _restaurant_id()
    menu, category = await _menu_and_category(client, rid)
    item = await _create_item(client, rid, category["id"])
    url = f"/v1/restaurants/{rid}/categories/{category['id']}"

    for change in ({"name": "Tonight only"}, {"description": "While it lasts"}, {"sort_order": 7}):
        response = await client.patch(url, headers=ADMIN, json=change)
        assert response.status_code == 200, response.text
        body = response.json()
        assert {k: body[k] for k in change} == change
        assert [i["id"] for i in body["items"]] == [item["id"]]
        assert body["items"][0]["option_groups"] == item["option_groups"]

    tree = (await client.get(f"/v1/restaurants/{rid}/menu", headers=ADMIN)).json()
    stored = next(c for m in tree if m["id"] == menu["id"] for c in m["categories"])
    assert (stored["name"], stored["description"], stored["sort_order"]) == ("Tonight only", "While it lasts", 7)

    # The sibling routes return the same fully loaded shapes.
    renamed = await client.patch(f"/v1/restaurants/{rid}/menus/{menu['id']}", headers=ADMIN, json={"name": "Late"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["categories"][0]["items"][0]["option_groups"] == item["option_groups"]
    reordered = await client.patch(f"/v1/restaurants/{rid}/items/{item['id']}", headers=ADMIN, json={"sort_order": 3})
    assert reordered.status_code == 200 and reordered.json()["option_groups"] == item["option_groups"]
    await client.patch(f"/v1/restaurants/{rid}/menus/{menu['id']}", headers=ADMIN, json={"is_active": False})


async def _menu_ids(client: httpx.AsyncClient, rid: uuid.UUID) -> tuple[set[str], set[str], set[str]]:
    tree = (await client.get(f"/v1/restaurants/{rid}/menu", headers=ADMIN)).json()
    categories = [c for m in tree for c in m["categories"]]
    return (
        {m["id"] for m in tree},
        {c["id"] for c in categories},
        {i["id"] for c in categories for i in c["items"]},
    )


async def test_delete_category_refuses_while_it_has_items(harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = harness
    rid = await _restaurant_id()
    menu, category = await _menu_and_category(client, rid)
    spare = (
        await client.post(f"/v1/restaurants/{rid}/menus/{menu['id']}/categories", headers=ADMIN, json={"name": "Spare"})
    ).json()
    item = await _create_item(client, rid, category["id"])
    url = f"/v1/restaurants/{rid}/categories/{category['id']}"

    refused = await client.delete(url, headers=ADMIN)
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["error"] == "CATEGORY_NOT_EMPTY"
    # The message names the one way out and does not suggest archiving, which is not enough.
    assert "1 item." in detail["message"] and "Move them to another category first" in detail["message"]
    assert "archive them" not in detail["message"].lower()
    assert (detail["items"], detail["archived_items"]) == (1, 0)
    _, categories, items = await _menu_ids(client, rid)
    assert category["id"] in categories and item["id"] in items

    # Archiving does not make the item disposable: its row must outlive the category.
    await client.delete(f"/v1/restaurants/{rid}/items/{item['id']}", headers=ADMIN)
    refused = await client.delete(url, headers=ADMIN)
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["error"] == "CATEGORY_NOT_EMPTY"
    assert "archived" in detail["message"] and "Move them to another category first" in detail["message"]
    assert (detail["items"], detail["archived_items"]) == (0, 1)
    assert item["id"] in (await _menu_ids(client, rid))[2]

    # Once the item is moved out, the empty category can go, and the item is still there.
    moved = await client.patch(
        f"/v1/restaurants/{rid}/items/{item['id']}", headers=ADMIN, json={"category_id": spare["id"]}
    )
    assert moved.status_code == 200, moved.text
    assert (await client.delete(url, headers=ADMIN)).status_code == 204
    _, categories, items = await _menu_ids(client, rid)
    assert category["id"] not in categories and item["id"] in items
    await client.patch(f"/v1/restaurants/{rid}/menus/{menu['id']}", headers=ADMIN, json={"is_active": False})


async def test_delete_menu_refuses_while_it_has_items(harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = harness
    rid = await _restaurant_id()
    menu, category = await _menu_and_category(client, rid)
    item = await _create_item(client, rid, category["id"])
    url = f"/v1/restaurants/{rid}/menus/{menu['id']}"

    refused = await client.delete(url, headers=ADMIN)
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["error"] == "MENU_NOT_EMPTY"
    assert "1 item" in detail["message"]
    menus, categories, items = await _menu_ids(client, rid)
    assert menu["id"] in menus and category["id"] in categories and item["id"] in items
    await client.delete(f"/v1/restaurants/{rid}/items/{item['id']}", headers=ADMIN)
    await client.patch(url, headers=ADMIN, json={"is_active": False})

    # A menu whose categories hold no items is deleted together with those categories.
    empty_menu, empty_category = await _menu_and_category(client, rid)
    assert (await client.delete(f"/v1/restaurants/{rid}/menus/{empty_menu['id']}", headers=ADMIN)).status_code == 204
    menus, categories, _ = await _menu_ids(client, rid)
    assert empty_menu["id"] not in menus and empty_category["id"] not in categories


# --- Concurrent and oversized webhook deliveries ---------------------------------------------


# The Meta webhook is only served with WHATSAPP_PROVIDER=meta; these come from its own tests.
from tests.test_meta_webhook import _inbound as _meta_inbound  # noqa: E402
from tests.test_meta_webhook import _signed, meta_harness  # noqa: E402, F401


def _new_wa_id() -> str:
    return "1999" + str(uuid.uuid4().int)[:10]


async def _stored_for(wa_id: str) -> tuple[int, int, list[Message]]:
    """(customers, conversations, inbound messages) stored for one WhatsApp sender."""
    from app.models import Customer

    async with get_sessionmaker()() as s:
        restaurant = await s.get(Restaurant, await _restaurant_id())
        await set_tenant(s, restaurant.tenant_id)
        customers = list(await s.scalars(select(Customer).where(Customer.wa_id == wa_id)))
        ids = [c.id for c in customers]
        conversations_ = list(await s.scalars(select(Conversation).where(Conversation.customer_id.in_(ids))))
        messages = list(
            await s.scalars(
                select(Message)
                .where(Message.conversation_id.in_([c.id for c in conversations_]), Message.direction == "in")
                .order_by(Message.seq)
            )
        )
        return len(customers), len(conversations_), messages


async def test_concurrent_upserts_of_a_new_customer(engine_ready: None) -> None:
    import asyncio

    from app.services import conversations

    wa_id = _new_wa_id()
    async with get_sessionmaker()() as s:
        restaurant = await s.get(Restaurant, await _restaurant_id())
    tenant_id, restaurant_id = restaurant.tenant_id, restaurant.id

    async def first_contact() -> tuple[uuid.UUID, uuid.UUID]:
        async with get_sessionmaker()() as s:
            await set_tenant(s, tenant_id)
            customer = await conversations.upsert_customer(s, tenant_id, wa_id=wa_id, name="Sam")
            conversation = await conversations.get_or_open_conversation(
                s,
                tenant_id=tenant_id,
                restaurant_id=restaurant_id,
                customer=customer,
                channel="whatsapp",
                channel_account_id=None,
            )
            await s.commit()
            return customer.id, conversation.id

    results = await asyncio.gather(*(first_contact() for _ in range(8)))
    assert len({customer_id for customer_id, _ in results}) == 1
    assert len({conversation_id for _, conversation_id in results}) == 1
    customers, conversations_, _ = await _stored_for(wa_id)
    assert (customers, conversations_) == (1, 1)

    # A later contact keeps the stored name and picks up a changed wa_id.
    async with get_sessionmaker()() as s:
        await set_tenant(s, tenant_id)
        again = await conversations.upsert_customer(s, tenant_id, wa_id=wa_id, name="Someone Else")
        assert (again.id, again.name, again.wa_id) == (results[0][0], "Sam", wa_id)


async def test_concurrent_first_messages_from_a_new_customer(meta_harness) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    import asyncio

    client, _, _, app = meta_harness
    wa_id = _new_wa_id()
    deliveries = [_signed(_meta_inbound(wa_id, f"wamid.{uuid.uuid4().hex}", f"message {n}")) for n in range(8)]
    responses = await asyncio.gather(
        *(client.post("/v1/webhooks/whatsapp", content=raw, headers=headers) for raw, headers in deliveries)
    )
    assert [r.status_code for r in responses] == [200] * 8
    customers, conversations_, messages = await _stored_for(wa_id)
    assert (customers, conversations_) == (1, 1)
    assert sorted(m.content["text"] for m in messages) == [f"message {n}" for n in range(8)]
    assert app.state.inbound_queue._queue.qsize() == 8


async def test_concurrent_redeliveries_store_one_message(meta_harness) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    import asyncio

    client, _, _, app = meta_harness
    wa_id = _new_wa_id()
    raw, headers = _signed(_meta_inbound(wa_id, f"wamid.{uuid.uuid4().hex}", "one burger please"))
    responses = await asyncio.gather(
        *(client.post("/v1/webhooks/whatsapp", content=raw, headers=headers) for _ in range(10))
    )
    assert [r.status_code for r in responses] == [200] * 10
    customers, conversations_, messages = await _stored_for(wa_id)
    assert (customers, conversations_, len(messages)) == (1, 1, 1)
    assert app.state.inbound_queue._queue.qsize() == 1


async def test_overlong_inbound_text_is_truncated(meta_harness) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    import time

    from app.api.routes.webhooks import MAX_INBOUND_TEXT_CHARS

    client, *_ = meta_harness
    huge = "a" * 200_000  # no "@": the input that used to stall email masking for minutes

    meta_wa_id = _new_wa_id()
    raw, headers = _signed(_meta_inbound(meta_wa_id, f"wamid.{uuid.uuid4().hex}", huge))
    started = time.perf_counter()
    response = await client.post("/v1/webhooks/whatsapp", content=raw, headers=headers)
    assert response.status_code == 200
    assert time.perf_counter() - started < 2

    _, _, messages = await _stored_for(meta_wa_id)
    assert [m.content["text"] for m in messages] == ["a" * MAX_INBOUND_TEXT_CHARS]


async def test_overlong_twilio_text_is_truncated(harness) -> None:  # type: ignore[no-untyped-def]
    import time

    from app.api.routes.webhooks import MAX_INBOUND_TEXT_CHARS

    client, *_ = harness
    wa_id = _new_wa_id()
    started = time.perf_counter()
    response = await _post_signed(client, INBOUND_PATH, INBOUND_URL, _inbound(wa_id, _sid(), "a" * 200_000))
    assert response.status_code == 200
    assert time.perf_counter() - started < 2
    _, _, messages = await _stored_for(wa_id)
    assert [m.content["text"] for m in messages] == ["a" * MAX_INBOUND_TEXT_CHARS]


async def test_overlong_inbound_text_drops_the_raw_payload(meta_harness, monkeypatch) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    """With raw payload storage on, the raw copy must not smuggle the full body past the cap."""
    from app.api.routes import webhooks
    from app.api.routes.webhooks import MAX_INBOUND_TEXT_CHARS

    client, *_ = meta_harness
    keep_raw = webhooks.get_settings().model_copy(update={"store_raw_webhook_payloads": True})
    monkeypatch.setattr(webhooks, "get_settings", lambda: keep_raw)

    wa_id = _new_wa_id()
    for body in ("a normal message", "b" * 200_000):
        raw, headers = _signed(_meta_inbound(wa_id, f"wamid.{uuid.uuid4().hex}", body))
        assert (await client.post("/v1/webhooks/whatsapp", content=raw, headers=headers)).status_code == 200

    _, _, (normal, huge) = await _stored_for(wa_id)
    assert normal.content["text"] == "a normal message" and normal.content["raw"]
    assert huge.content["text"] == "b" * MAX_INBOUND_TEXT_CHARS
    assert "raw" not in huge.content
    assert len(json.dumps(huge.content)) < MAX_INBOUND_TEXT_CHARS + 200


async def test_inbound_message_does_not_deadlock_with_a_turn_in_flight(meta_harness) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    """A worker turn updates the conversation and then the customer. A message arriving in
    between must wait for the turn, not hold a lock the turn needs next."""
    import asyncio

    from app.models import Customer

    client, *_ = meta_harness
    wa_id = _new_wa_id()
    raw, headers = _signed(_meta_inbound(wa_id, f"wamid.{uuid.uuid4().hex}", "hello"))
    assert (await client.post("/v1/webhooks/whatsapp", content=raw, headers=headers)).status_code == 200

    async with get_sessionmaker()() as turn:
        restaurant = await turn.get(Restaurant, await _restaurant_id())
        await set_tenant(turn, restaurant.tenant_id)
        customer = await turn.scalar(select(Customer).where(Customer.wa_id == wa_id))
        conversation = await turn.scalar(select(Conversation).where(Conversation.customer_id == customer.id))
        conversation.state = {"pending": "something"}
        await turn.flush()

        raw, headers = _signed(_meta_inbound(wa_id, f"wamid.{uuid.uuid4().hex}", "and fries"))
        second = asyncio.create_task(client.post("/v1/webhooks/whatsapp", content=raw, headers=headers))
        await asyncio.sleep(0.5)  # the webhook is now waiting for the conversation row
        assert not second.done()

        customer.name = "Sam"
        await asyncio.wait_for(turn.flush(), timeout=0.8)  # under Postgres's 1 s deadlock_timeout
        await turn.commit()

    assert (await second).status_code == 200
    customers, conversations_, messages = await _stored_for(wa_id)
    assert (customers, conversations_) == (1, 1)
    assert [m.content["text"] for m in messages] == ["hello", "and fries"]


async def test_delete_menu_sees_a_category_added_while_it_runs(harness) -> None:  # type: ignore[no-untyped-def]
    """A category (with an item) committed while the delete is in flight must be counted,
    not swept away by the cascade."""
    import asyncio

    from app.models import MenuCategory, MenuItem

    client, *_ = harness
    rid = await _restaurant_id()
    menu = (await client.post(f"/v1/restaurants/{rid}/menus", headers=ADMIN, json={"name": "Racy"})).json()
    url = f"/v1/restaurants/{rid}/menus/{menu['id']}"

    async with get_sessionmaker()() as other:
        restaurant = await other.get(Restaurant, rid)
        await set_tenant(other, restaurant.tenant_id)
        category = MenuCategory(tenant_id=restaurant.tenant_id, menu_id=uuid.UUID(menu["id"]), name="Late addition")
        other.add(category)
        await other.flush()
        item = MenuItem(
            tenant_id=restaurant.tenant_id,
            restaurant_id=rid,
            category_id=category.id,
            code="R" + uuid.uuid4().hex[:8].upper(),
            name="Late item",
            price_minor=500,
        )
        other.add(item)
        await other.flush()
        item_id = str(item.id)

        deletion = asyncio.create_task(client.delete(url, headers=ADMIN))
        await asyncio.sleep(0.5)
        assert not deletion.done()  # it waits for the category insert, which references the menu
        await other.commit()

    refused = await deletion
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["error"] == "MENU_NOT_EMPTY"
    menus, _, items = await _menu_ids(client, rid)
    assert menu["id"] in menus and item_id in items
    await client.delete(f"/v1/restaurants/{rid}/items/{item_id}", headers=ADMIN)
    await client.patch(url, headers=ADMIN, json={"is_active": False})
