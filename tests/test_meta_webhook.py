"""The Meta Cloud API webhook, served when WHATSAPP_PROVIDER=meta."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import AsyncIterator

import pytest_asyncio
from sqlalchemy import select

from app.ai.fake_llm import text_response, tool_call
from app.config import get_settings
from app.db.session import get_sessionmaker, set_tenant
from app.models import Conversation, Message
from tests.conftest import new_wa_id

# With Meta the channel account's external_id is the phone_number_id. Routing only
# compares the stored value, so the seeded account serves both providers' tests.
PHONE_NUMBER_ID = "14155238886"


@pytest_asyncio.fixture
async def meta_harness(harness) -> AsyncIterator[tuple]:  # type: ignore[no-untyped-def, type-arg]
    client, llm, sender, app = harness
    settings = get_settings().model_copy(update={"whatsapp_provider": "meta"})
    app.dependency_overrides[get_settings] = lambda: settings
    yield client, llm, sender, app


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


async def test_verify_handshake(meta_harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = meta_harness
    ok = await client.get(
        "/v1/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "test-verify-token", "hub.challenge": "12345"},
    )
    assert ok.status_code == 200 and ok.text == "12345"
    bad = await client.get(
        "/v1/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "12345"}
    )
    assert bad.status_code == 403


async def test_rejects_bad_signature(meta_harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = meta_harness
    raw, headers = _signed(_inbound("15125550111", "wamid.sig", "hi"))
    headers["X-Hub-Signature-256"] = "sha256=" + "0" * 64
    response = await client.post("/v1/webhooks/whatsapp", content=raw, headers=headers)
    assert response.status_code == 401


async def test_twilio_routes_are_not_served_with_meta(meta_harness) -> None:  # type: ignore[no-untyped-def]
    client, *_ = meta_harness
    assert (await client.post("/v1/webhooks/twilio/whatsapp", data={"Body": "hi"})).status_code == 404
    assert (await client.post("/v1/webhooks/twilio/status", data={"MessageStatus": "sent"})).status_code == 404


async def test_inbound_message_is_answered_and_deduped(meta_harness) -> None:  # type: ignore[no-untyped-def]
    client, llm, sender, app = meta_harness
    wa_id = new_wa_id()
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
