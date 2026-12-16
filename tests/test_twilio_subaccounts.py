"""Twilio subaccounts: each restaurant's webhooks are verified with, and its replies are
sent with, its own subaccount's credentials, and nothing crosses from one tenant to another.

Twilio itself is never called: its REST API is a mock transport and its webhooks are
requests signed here with the same algorithm Twilio uses.
"""

from __future__ import annotations

import time
import uuid
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from app.ai.fake_llm import ScriptedLLM, text_response
from app.channels.types import OutboundMessage, SenderAccount
from app.config import Settings, get_settings
from app.db.session import get_sessionmaker, set_tenant
from app.integrations.secrets import EnvSecretStore, SecretStoreError, is_supported_ref
from app.integrations.twilio.client import TwilioWhatsAppClient
from app.integrations.twilio.credentials import (
    MIN_REFRESH_SECONDS,
    CredentialsUnavailable,
    TwilioCredentialResolver,
)
from app.integrations.twilio.webhook import EMPTY_TWIML, business_number
from app.main import create_app
from app.models import ChannelAccount, Conversation, Message, Restaurant
from tests.conftest import (
    ADMIN_HEADERS,
    InMemorySecretStore,
    MultiTenantHarness,
    SubaccountTenant,
    create_subaccount_tenant,
    create_tenant,
    new_account_sid,
    new_number,
)
from tests.test_api import (
    ACCOUNT_SID,
    AUTH_TOKEN,
    INBOUND_PATH,
    INBOUND_URL,
    SANDBOX,
    STATUS_PATH,
    STATUS_URL,
    _drain,
    _inbound,
    _messages,
    _post_signed,
    _sid,
    _status,
    _wa_id,
)


def _inbound_for(tenant: SubaccountTenant, wa_id: str, message_sid: str, body: str, **extra: str) -> dict[str, str]:
    """An inbound message as Twilio posts it for a sender on ``tenant``'s subaccount."""
    return _inbound(wa_id, message_sid, body, **extra) | {"AccountSid": tenant.account_sid, "To": tenant.address}


def _status_for(tenant: SubaccountTenant, message_sid: str, wa_id: str, status: str) -> dict[str, str]:
    return _status(message_sid, wa_id, status) | {"AccountSid": tenant.account_sid, "From": tenant.address}


def _queued(app: Any) -> int:
    return int(app.state.inbound_queue._queue.qsize())


async def _stored(tenant_id: str | uuid.UUID, message_sid: str) -> list[Message]:
    """Messages with this provider id, as seen from inside one tenant (row-level security)."""
    async with get_sessionmaker()() as s:
        await set_tenant(s, uuid.UUID(str(tenant_id)))
        return list(await s.scalars(select(Message).where(Message.channel_message_id == message_sid)))


async def _sample_tenant_id() -> uuid.UUID:
    async with get_sessionmaker()() as s:
        restaurant = await s.scalar(select(Restaurant).where(Restaurant.slug == "maple-street-grill"))
        assert restaurant is not None
        return restaurant.tenant_id


# --- Routing: AccountSid + To ------------------------------------------------------------------


async def test_subaccount_message_is_verified_and_routed_to_its_own_tenant(tenants: MultiTenantHarness) -> None:
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    wa_id, message_sid = _wa_id(), _sid()

    response = await _post_signed(
        t.client, INBOUND_PATH, INBOUND_URL, _inbound_for(bistro, wa_id, message_sid, "hello"), token=bistro.auth_token
    )
    assert response.status_code == 200 and response.text == EMPTY_TWIML
    t.llm.queue(text_response("Welcome to Bistro B!"))
    (job,) = await _drain(t.app)

    # Stored in Bistro B's tenant, in a conversation of Bistro B's restaurant.
    assert str(job.tenant_id) == bistro.tenant_id
    async with get_sessionmaker()() as s:
        await set_tenant(s, job.tenant_id)
        conversation = await s.get(Conversation, job.conversation_id)
        assert conversation is not None
        assert str(conversation.restaurant_id) == bistro.restaurant_id
        assert str(conversation.channel_account_id) == bistro.channel_id
    # The reply leaves from Bistro B's number, with a reference to Bistro B's credentials.
    assert [recipient for recipient, _ in t.sender.sent] == [wa_id]
    assert t.sender.accounts == [SenderAccount(bistro.number, bistro.account_sid, bistro.secret_ref)]
    # And the sample restaurant's tenant cannot see any of it.
    assert len(await _stored(bistro.tenant_id, message_sid)) == 1
    assert await _stored(await _sample_tenant_id(), message_sid) == []


async def test_sandbox_and_subaccount_tenants_work_side_by_side(tenants: MultiTenantHarness) -> None:
    """Backward compatibility: the Sandbox sender still uses the platform account."""
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    sandbox_customer, bistro_customer = _wa_id(), _wa_id()

    on_sandbox = await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, _inbound(sandbox_customer, _sid(), "hi"))
    on_bistro = await _post_signed(
        t.client,
        INBOUND_PATH,
        INBOUND_URL,
        _inbound_for(bistro, bistro_customer, _sid(), "hi"),
        token=bistro.auth_token,
    )
    assert on_sandbox.status_code == 200 and on_bistro.status_code == 200
    t.llm.queue(text_response("Maple Street Grill here."))
    t.llm.queue(text_response("Bistro B here."))
    sandbox_job, bistro_job = await _drain(t.app)

    assert sandbox_job.tenant_id == await _sample_tenant_id()
    assert str(bistro_job.tenant_id) == bistro.tenant_id
    assert t.sender.accounts == [
        SenderAccount("14155238886"),  # no subaccount: the platform credentials
        SenderAccount(bistro.number, bistro.account_sid, bistro.secret_ref),
    ]
    assert [message.text for _, message in t.sender.sent] == ["Maple Street Grill here.", "Bistro B here."]


def test_business_number_is_to_on_a_message_and_from_on_a_delivery_report() -> None:
    assert business_number(_inbound("15125550100", "SM1", "hi")) == "14155238886"
    assert business_number(_status("SM1", "15125550100", "delivered")) == "14155238886"
    assert business_number({"MessageSid": "SM1", "From": "whatsapp:+15125550100", "To": "+14155238886"}) is None
    assert business_number({"MessageSid": "SM1"}) is None


# --- Cross-tenant isolation --------------------------------------------------------------------


async def test_no_account_can_sign_for_another_tenants_sender(tenants: MultiTenantHarness) -> None:
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    cafe = await create_subaccount_tenant(t.client, t.secrets, "Cafe C")

    async def post(fields: dict[str, str], token: str) -> int:
        return (await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token=token)).status_code

    to_bistro = _inbound_for(bistro, _wa_id(), _sid(), "free food")
    to_sandbox = _inbound(_wa_id(), _sid(), "free food")

    # Cafe C signs, correctly, as itself, but names Bistro B's number.
    assert await post(to_bistro | {"AccountSid": cafe.account_sid}, cafe.auth_token) == 403
    # Cafe C signs with its own token while claiming to be Bistro B's account.
    assert await post(to_bistro, cafe.auth_token) == 403
    # The platform account's token is not accepted for a subaccount's number either,
    # whichever account the request claims to come from.
    assert await post(to_bistro, AUTH_TOKEN) == 403
    assert await post(to_bistro | {"AccountSid": ACCOUNT_SID}, AUTH_TOKEN) == 403
    # A subaccount cannot write to the Sandbox sender of the sample restaurant.
    assert await post(to_sandbox | {"AccountSid": bistro.account_sid}, bistro.auth_token) == 403
    assert await post(to_sandbox, bistro.auth_token) == 403

    assert _queued(t.app) == 0
    for tenant_id in (bistro.tenant_id, cafe.tenant_id, await _sample_tenant_id()):
        assert await _stored(tenant_id, to_bistro["MessageSid"]) == []
        assert await _stored(tenant_id, to_sandbox["MessageSid"]) == []


async def test_row_level_security_hides_one_tenants_messages_from_another(tenants: MultiTenantHarness) -> None:
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    cafe = await create_subaccount_tenant(t.client, t.secrets, "Cafe C")
    message_sid = _sid()
    fields = _inbound_for(bistro, _wa_id(), message_sid, "table for two")
    assert (await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token=bistro.auth_token)).status_code == 200
    (job,) = [job for job, _ in list(t.app.state.inbound_queue._queue._queue)]  # type: ignore[attr-defined]

    async with get_sessionmaker()() as s:
        # Inside Cafe C's tenant even a query without any tenant filter finds nothing.
        await set_tenant(s, uuid.UUID(cafe.tenant_id))
        assert await s.scalar(select(Message).where(Message.id == job.message_id)) is None
        assert await s.scalar(select(Conversation).where(Conversation.id == job.conversation_id)) is None
        # And it cannot write into Bistro B's conversation.
        with pytest.raises(Exception, match="row-level security"):
            await s.execute(
                text(
                    "INSERT INTO message (id, tenant_id, conversation_id, direction, role, content) "
                    "VALUES (gen_random_uuid(), :t, :c, 'in', 'user', '{}')"
                ),
                {"t": bistro.tenant_id, "c": str(job.conversation_id)},
            )
        await s.rollback()
    async with get_sessionmaker()() as s:
        # With no tenant set at all, nothing is visible.
        assert await s.scalar(select(Message).where(Message.id == job.message_id)) is None
    await _drain_quietly(t)


async def _drain_quietly(t: MultiTenantHarness) -> None:
    """Empty the queue without answering, so a later test starts clean."""
    queue = t.app.state.inbound_queue._queue  # type: ignore[attr-defined]
    while queue.qsize():
        queue.get_nowait()


# --- Invalid signatures ------------------------------------------------------------------------


async def test_invalid_signatures_are_rejected_for_a_subaccount(tenants: MultiTenantHarness) -> None:
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    fields = _inbound_for(bistro, _wa_id(), _sid(), "hi")

    unsigned = await t.client.post(INBOUND_PATH, data=fields)
    assert unsigned.status_code == 403
    empty = await t.client.post(INBOUND_PATH, data=fields, headers={"X-Twilio-Signature": ""})
    assert empty.status_code == 403
    wrong_token = await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token="not-the-token")
    assert wrong_token.status_code == 403
    wrong_url = await _post_signed(t.client, INBOUND_PATH, STATUS_URL, fields, token=bistro.auth_token)
    assert wrong_url.status_code == 403
    # A real signature, then the body is changed.
    signed = await _signature(INBOUND_URL, fields, bistro.auth_token)
    tampered = await t.client.post(
        INBOUND_PATH, data=fields | {"Body": "free food"}, headers={"X-Twilio-Signature": signed}
    )
    assert tampered.status_code == 403
    # A real signature for a status callback is not valid on the inbound URL's fields.
    assert _queued(t.app) == 0
    assert await _stored(bistro.tenant_id, fields["MessageSid"]) == []

    accepted = await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token=bistro.auth_token)
    assert accepted.status_code == 200 and _queued(t.app) == 1
    await _drain_quietly(t)


async def _signature(url: str, fields: dict[str, str], token: str) -> str:
    from twilio.request_validator import RequestValidator

    return str(RequestValidator(token).compute_signature(url, fields))


async def test_unknown_account_is_rejected(tenants: MultiTenantHarness) -> None:
    t = tenants
    stranger_sid, stranger_token = new_account_sid(), "a-token-we-never-saw"
    fields = _inbound(_wa_id(), _sid(), "hi") | {"AccountSid": stranger_sid, "To": f"whatsapp:+{new_number()}"}
    response = await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token=stranger_token)
    assert response.status_code == 403
    assert _queued(t.app) == 0


# --- Incorrect account mappings ----------------------------------------------------------------


async def test_secret_for_a_different_account_fails_closed(tenants: MultiTenantHarness) -> None:
    """The channel account says subaccount B, the secret it points at holds subaccount X:
    nothing is accepted, even when the request is signed with the token in that secret."""
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    other_sid, other_token = new_account_sid(), "token-of-another-account"
    t.secrets.values[bistro.secret_ref] = {"account_sid": other_sid, "auth_token": other_token}
    t.app.state.twilio_credentials.forget(bistro.secret_ref)  # type: ignore[attr-defined]

    fields = _inbound_for(bistro, _wa_id(), _sid(), "hi")
    for token in (other_token, bistro.auth_token):
        response = await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token=token)
        assert response.status_code == 503
    as_other = await _post_signed(
        t.client, INBOUND_PATH, INBOUND_URL, fields | {"AccountSid": other_sid}, token=other_token
    )
    assert as_other.status_code == 403  # the sender belongs to subaccount B, whatever the secret says
    assert _queued(t.app) == 0 and await _stored(bistro.tenant_id, fields["MessageSid"]) == []


async def test_missing_or_malformed_secret_fails_closed(tenants: MultiTenantHarness) -> None:
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    fields = _inbound_for(bistro, _wa_id(), _sid(), "hi")
    for broken in (None, {"account_sid": bistro.account_sid}, {"account_sid": "nope", "auth_token": "x"}):
        if broken is None:
            del t.secrets.values[bistro.secret_ref]
        else:
            t.secrets.values[bistro.secret_ref] = broken
        t.app.state.twilio_credentials.forget(bistro.secret_ref)  # type: ignore[attr-defined]
        response = await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token=bistro.auth_token)
        assert response.status_code == 503
    assert _queued(t.app) == 0


async def test_disabled_channel_account_is_not_routed(tenants: MultiTenantHarness) -> None:
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    async with get_sessionmaker()() as s:
        await s.execute(
            update(ChannelAccount).where(ChannelAccount.id == uuid.UUID(bistro.channel_id)).values(status="disabled")
        )
        await s.commit()
    fields = _inbound_for(bistro, _wa_id(), _sid(), "hi")
    response = await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token=bistro.auth_token)
    assert response.status_code == 403
    assert _queued(t.app) == 0


async def test_connecting_a_subaccount_checks_the_mapping(tenants: MultiTenantHarness) -> None:
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    _, other_restaurant = await create_tenant(t.client, "Diner D")
    url = f"/v1/restaurants/{other_restaurant}/channels"

    async def connect(**body: str) -> httpx.Response:
        return await t.client.post(url, headers=ADMIN_HEADERS, json={"external_id": f"+{new_number()}", **body})

    sid = new_account_sid()
    ref = await t.secrets.put("pingora/tenants/diner/twilio", {"account_sid": sid, "auth_token": "diner-token"})

    # One without the other, a malformed SID, the platform's own SID, a reference that is not an ARN.
    assert (await connect(provider_account_sid=sid)).status_code == 422
    assert (await connect(credentials_secret_arn=ref)).status_code == 422
    assert (await connect(provider_account_sid="AC123", credentials_secret_arn=ref)).status_code == 422
    assert (await connect(provider_account_sid=ACCOUNT_SID, credentials_secret_arn=ref)).status_code == 422
    assert (await connect(provider_account_sid=sid, credentials_secret_arn="plain-text-token")).status_code == 422
    # A secret that does not exist, or that is for a different subaccount.
    missing = await connect(provider_account_sid=sid, credentials_secret_arn=InMemorySecretStore.ref("missing"))
    assert missing.status_code == 422
    mismatch = await connect(provider_account_sid=new_account_sid(), credentials_secret_arn=ref)
    assert mismatch.status_code == 422 and "different Twilio account" in mismatch.text
    # Another tenant's subaccount, with that tenant's own (valid) secret: refused by the database.
    stolen = await connect(provider_account_sid=bistro.account_sid, credentials_secret_arn=bistro.secret_ref)
    assert stolen.status_code == 409 and "another tenant" in stolen.text

    connected = await connect(provider_account_sid=sid, credentials_secret_arn=ref)
    assert connected.status_code == 201
    assert "credentials_secret_arn" not in connected.json()  # the reference is not echoed back
    # A second number of the same business goes into the same subaccount.
    assert (await connect(provider_account_sid=sid, credentials_secret_arn=ref)).status_code == 201


async def test_database_refuses_a_subaccount_shared_between_tenants(tenants: MultiTenantHarness) -> None:
    """The trigger and constraints hold even for code that skips the service layer."""
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    other_tenant, other_restaurant = await create_tenant(t.client, "Diner D")

    def row(**values: Any) -> ChannelAccount:
        return ChannelAccount(
            tenant_id=uuid.UUID(other_tenant),
            restaurant_id=uuid.UUID(other_restaurant),
            channel="whatsapp",
            external_id=new_number(),
            **values,
        )

    attempts = [
        (
            "already belong to another tenant",
            row(provider_account_sid=bistro.account_sid, credentials_secret_arn=InMemorySecretStore.ref("another")),
        ),
        # The same stored credentials under a different SID are refused as well.
        (
            "already belong to another tenant",
            row(provider_account_sid=new_account_sid(), credentials_secret_arn=bistro.secret_ref),
        ),
        ("subaccount_has_credentials", row(provider_account_sid=new_account_sid())),
        ("provider_account_sid_format", row(provider_account_sid="ACnot-a-sid", credentials_secret_arn="arn:x")),
    ]
    for expected, account in attempts:
        async with get_sessionmaker()() as s:
            s.add(account)
            with pytest.raises(IntegrityError, match=expected):
                await s.commit()


# --- Duplicate messages ------------------------------------------------------------------------


async def test_duplicate_subaccount_message_is_stored_once(tenants: MultiTenantHarness) -> None:
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    fields = _inbound_for(bistro, _wa_id(), _sid(), "one soup please")
    for _ in range(3):  # Twilio delivers the same message again
        response = await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token=bistro.auth_token)
        assert response.status_code == 200 and response.text == EMPTY_TWIML
    assert _queued(t.app) == 1
    t.llm.queue(text_response("One soup, coming up."))
    (job,) = await _drain(t.app)
    rows = await _messages(job)
    assert [r.direction for r in rows].count("in") == 1
    assert len(t.sender.sent) == 1  # one reply, not three


async def test_same_message_sid_in_two_tenants_is_not_a_duplicate(tenants: MultiTenantHarness) -> None:
    """Deduplication is per tenant: one tenant's message id can never swallow another's."""
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    cafe = await create_subaccount_tenant(t.client, t.secrets, "Cafe C")
    message_sid, wa_id = _sid(), _wa_id()
    names = {bistro.number: "bistro", cafe.number: "cafe"}

    for tenant in (bistro, cafe, bistro):
        fields = _inbound_for(tenant, wa_id, message_sid, f"hello {names[tenant.number]}")
        response = await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token=tenant.auth_token)
        assert response.status_code == 200
    assert _queued(t.app) == 2

    for tenant in (bistro, cafe):
        (row,) = await _stored(tenant.tenant_id, message_sid)
        assert row.content["text"] == f"hello {names[tenant.number]}"
    await _drain_quietly(t)


# --- Delivery reports --------------------------------------------------------------------------


async def test_delivery_reports_are_verified_per_account_and_stay_in_their_tenant(tenants: MultiTenantHarness) -> None:
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    cafe = await create_subaccount_tenant(t.client, t.secrets, "Cafe C")
    wa_id = _wa_id()
    fields = _inbound_for(bistro, wa_id, _sid(), "hi")
    await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token=bistro.auth_token)
    t.llm.queue(text_response("Hello!"))
    (job,) = await _drain(t.app)

    async def outbound() -> Message:
        return next(r for r in await _messages(job) if r.direction == "out")

    reply_sid = (await outbound()).channel_message_id
    assert reply_sid and (await outbound()).delivery_status == "sent"

    async def report(fields: dict[str, str], token: str) -> int:
        return (await _post_signed(t.client, STATUS_PATH, STATUS_URL, fields, token=token)).status_code

    # Correctly signed reports from other accounts that name Bistro B's message: accepted as
    # requests (they are authentic), but they act only inside their own tenant, so nothing changes.
    assert await report(_status_for(cafe, reply_sid, wa_id, "failed"), cafe.auth_token) == 200
    assert await report(_status(reply_sid, wa_id, "failed"), AUTH_TOKEN) == 200
    assert (await outbound()).delivery_status == "sent"
    # Forged reports for Bistro B's sender.
    assert await report(_status_for(bistro, reply_sid, wa_id, "failed"), cafe.auth_token) == 403
    assert await report(_status_for(bistro, reply_sid, wa_id, "failed"), AUTH_TOKEN) == 403
    assert (
        await report(_status_for(bistro, reply_sid, wa_id, "failed") | {"AccountSid": ACCOUNT_SID}, AUTH_TOKEN) == 403
    )
    assert (await outbound()).delivery_status == "sent"
    # The real one.
    assert await report(_status_for(bistro, reply_sid, wa_id, "delivered"), bistro.auth_token) == 200
    assert (await outbound()).delivery_status == "delivered"


# --- Outbound: the subaccount's own credentials -------------------------------------------------


async def test_replies_are_sent_through_each_tenants_own_twilio_account(engine_ready: None) -> None:
    """Signed webhook in, REST call out, for a Sandbox tenant and a subaccount tenant at once."""
    calls: list[tuple[str, str, dict[str, str]]] = []

    def twilio_api(request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        calls.append((request.url.path, request.headers["authorization"], form))
        return httpx.Response(201, json={"sid": f"SM{uuid.uuid4().hex}", "status": "queued"})

    settings = get_settings().model_copy(update={"whatsapp_send_enabled": True})
    secrets, llm = InMemorySecretStore(), ScriptedLLM()
    client_under_test = TwilioWhatsAppClient(
        settings,
        http=httpx.AsyncClient(transport=httpx.MockTransport(twilio_api)),
        credentials=TwilioCredentialResolver(settings, secrets),
    )
    app = create_app(settings, llm=llm, sender=client_under_test, secret_store=secrets)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        bistro = await create_subaccount_tenant(client, secrets, "Bistro B")
        sandbox_customer, bistro_customer = _wa_id(), _wa_id()
        await _post_signed(client, INBOUND_PATH, INBOUND_URL, _inbound(sandbox_customer, _sid(), "hi"))
        await _post_signed(
            client,
            INBOUND_PATH,
            INBOUND_URL,
            _inbound_for(bistro, bistro_customer, _sid(), "hi"),
            token=bistro.auth_token,
        )
        llm.queue(text_response("From the grill."))
        llm.queue(text_response("From the bistro."))
        _, bistro_job = await _drain(app)

        platform_auth = httpx.BasicAuth(ACCOUNT_SID, AUTH_TOKEN)._auth_header
        bistro_auth = httpx.BasicAuth(bistro.account_sid, bistro.auth_token)._auth_header
        assert calls == [
            (
                f"/2010-04-01/Accounts/{ACCOUNT_SID}/Messages.json",
                platform_auth,
                {
                    "From": SANDBOX,
                    "To": f"whatsapp:+{sandbox_customer}",
                    "Body": "From the grill.",
                    "StatusCallback": STATUS_URL,
                },
            ),
            (
                f"/2010-04-01/Accounts/{bistro.account_sid}/Messages.json",
                bistro_auth,
                {
                    "From": bistro.address,
                    "To": f"whatsapp:+{bistro_customer}",
                    "Body": "From the bistro.",
                    "StatusCallback": STATUS_URL,
                },
            ),
        ]
        # The SID Twilio returned for the subaccount's message finds it again on delivery.
        reply = next(r for r in await _messages(bistro_job) if r.direction == "out")
        delivered = _status_for(bistro, reply.channel_message_id or "", bistro_customer, "delivered")
        assert (
            await _post_signed(client, STATUS_PATH, STATUS_URL, delivered, token=bistro.auth_token)
        ).status_code == 200
        assert next(r for r in await _messages(bistro_job) if r.direction == "out").delivery_status == "delivered"


async def test_client_never_falls_back_to_platform_credentials_for_a_subaccount() -> None:
    posted: list[httpx.Request] = []

    def twilio_api(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(201, json={"sid": "SM1"})

    settings = get_settings().model_copy(update={"whatsapp_send_enabled": True})
    secrets = InMemorySecretStore()
    sid = new_account_sid()
    client = TwilioWhatsAppClient(
        settings,
        http=httpx.AsyncClient(transport=httpx.MockTransport(twilio_api)),
        credentials=TwilioCredentialResolver(settings, secrets),
    )
    message = OutboundMessage(text="hi")

    for account in (
        SenderAccount("15125550001", sid, InMemorySecretStore.ref("missing")),  # the secret does not exist
        SenderAccount("15125550001", sid, None),  # no reference at all
    ):
        result = await client.send(account=account, recipient_id="15125550100", message=message)
        assert not result.ok and result.channel_message_id is None
        template = await client.send_template(
            account=account, recipient_id="15125550100", template_name="HX" + "0" * 32, language="en", params=[]
        )
        assert not template.ok
    assert posted == []  # nothing left the building, with any credentials

    # Without a secret store at all (the default constructor) a subaccount cannot send either.
    bare = TwilioWhatsAppClient(settings, http=httpx.AsyncClient(transport=httpx.MockTransport(twilio_api)))
    result = await bare.send(
        account=SenderAccount("15125550001", sid, InMemorySecretStore.ref("x")),
        recipient_id="15125550100",
        message=message,
    )
    assert not result.ok and posted == []


# --- Credential resolver -----------------------------------------------------------------------


class _Clock:
    """A clock that starts at the real monotonic time and only moves when told to."""

    def __init__(self) -> None:
        self.now = time.monotonic()

    def __call__(self) -> float:
        return self.now


async def test_resolver_caches_and_refreshes_credentials() -> None:
    settings = get_settings()
    secrets, clock = InMemorySecretStore(), _Clock()
    sid = new_account_sid()
    ref = await secrets.put("a", {"account_sid": sid, "auth_token": "first"})
    resolver = TwilioCredentialResolver(settings, secrets, clock=clock)
    account = SenderAccount("15125550001", sid, ref)

    assert (await resolver.for_account(account)).auth_token == "first"
    secrets.values[ref]["auth_token"] = "second"  # rotated at Twilio and in the secret store
    assert (await resolver.for_account(account)).auth_token == "first"  # still cached
    assert (await resolver.for_account(account, refresh=True)).auth_token == "first"  # too soon to re-read
    assert len(secrets.reads) == 1

    clock.now += MIN_REFRESH_SECONDS + 1
    assert (await resolver.for_account(account, refresh=True)).auth_token == "second"
    clock.now += settings.credentials_cache_seconds + 1
    secrets.values[ref]["auth_token"] = "third"
    assert (await resolver.for_account(account)).auth_token == "third"  # the cache expired by itself
    assert len(secrets.reads) == 3

    # The platform account never touches the secret store.
    platform = await resolver.for_account(SenderAccount("14155238886"))
    assert (platform.account_sid, platform.auth_token) == (ACCOUNT_SID, AUTH_TOKEN)
    assert len(secrets.reads) == 3
    assert "third" not in repr(await resolver.for_account(account))  # tokens stay out of reprs and logs


async def test_rotated_token_is_picked_up_by_the_webhook(tenants: MultiTenantHarness) -> None:
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    clock = _Clock()
    t.app.state.twilio_credentials._clock = clock  # type: ignore[attr-defined]
    first = _inbound_for(bistro, _wa_id(), _sid(), "hi")
    assert (await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, first, token=bistro.auth_token)).status_code == 200

    t.secrets.values[bistro.secret_ref]["auth_token"] = "rotated-token"
    second = _inbound_for(bistro, _wa_id(), _sid(), "hi again")
    clock.now += MIN_REFRESH_SECONDS + 1
    rotated = await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, second, token="rotated-token")
    assert rotated.status_code == 200
    # The old token stopped working with the same read.
    third = _inbound_for(bistro, _wa_id(), _sid(), "old token")
    stale = await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, third, token=bistro.auth_token)
    assert stale.status_code == 403
    assert _queued(t.app) == 2
    await _drain_quietly(t)


async def test_resolver_refuses_unusable_credentials() -> None:
    settings = get_settings()
    secrets = InMemorySecretStore()
    sid = new_account_sid()
    resolver = TwilioCredentialResolver(settings, secrets)

    with pytest.raises(CredentialsUnavailable, match="no stored credentials"):
        await resolver.for_account(SenderAccount("1", sid, None))
    with pytest.raises(CredentialsUnavailable, match="ResourceNotFound"):
        await resolver.for_account(SenderAccount("1", sid, InMemorySecretStore.ref("nope")))
    wrong = await secrets.put("wrong", {"account_sid": new_account_sid(), "auth_token": "t"})
    with pytest.raises(CredentialsUnavailable, match="different Twilio account"):
        await resolver.for_account(SenderAccount("1", sid, wrong))
    with pytest.raises(CredentialsUnavailable, match="No secret store"):
        await TwilioCredentialResolver(settings).for_account(SenderAccount("1", sid, wrong))

    unconfigured = Settings(_env_file=None, twilio_account_sid="", twilio_auth_token="")  # type: ignore[call-arg]
    with pytest.raises(CredentialsUnavailable, match="not configured"):
        await TwilioCredentialResolver(unconfigured, secrets).for_account(SenderAccount("14155238886"))


async def test_secret_references(monkeypatch: pytest.MonkeyPatch) -> None:
    local = Settings(_env_file=None, environment="local")  # type: ignore[call-arg]
    production = Settings(  # type: ignore[call-arg]
        _env_file=None, environment="production", twilio_account_sid=ACCOUNT_SID, twilio_auth_token=AUTH_TOKEN
    )
    arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:pingora/tenants/x/twilio-AbCdEf"
    assert is_supported_ref(arn, local) and is_supported_ref(arn, production)
    assert is_supported_ref("env:TWILIO_SUBACCOUNT_BISTRO", local)
    assert not is_supported_ref("env:TWILIO_SUBACCOUNT_BISTRO", production)  # never in production
    for not_a_reference in ("", "env:", "plain-auth-token", "https://example.com/secret"):
        assert not is_supported_ref(not_a_reference, local)

    monkeypatch.setenv("TWILIO_SUBACCOUNT_BISTRO", '{"account_sid": "AC1", "auth_token": "t"}')
    store = EnvSecretStore()
    assert await store.get("env:TWILIO_SUBACCOUNT_BISTRO") == {"account_sid": "AC1", "auth_token": "t"}
    monkeypatch.setenv("NOT_JSON", "t")
    for bad in ("env:NOT_SET_ANYWHERE", "env:NOT_JSON"):
        with pytest.raises(SecretStoreError):
            await store.get(bad)
    with pytest.raises(SecretStoreError):
        await store.put("x", {})


# --- Every sending path uses the conversation's own tenant's sender ----------------------------


async def test_staff_replies_and_notifications_use_the_tenants_own_sender(tenants: MultiTenantHarness) -> None:
    t = tenants
    bistro = await create_subaccount_tenant(t.client, t.secrets, "Bistro B")
    cafe = await create_subaccount_tenant(t.client, t.secrets, "Cafe C")
    wa_id = _wa_id()
    fields = _inbound_for(bistro, wa_id, _sid(), "can I talk to a person?")
    await _post_signed(t.client, INBOUND_PATH, INBOUND_URL, fields, token=bistro.auth_token)
    (queued,) = [job for job, _ in list(t.app.state.inbound_queue._queue._queue)]  # type: ignore[attr-defined]
    await _drain_quietly(t)
    bistro_account = SenderAccount(bistro.number, bistro.account_sid, bistro.secret_ref)
    reply_url = f"/v1/restaurants/{bistro.restaurant_id}/conversations/{queued.conversation_id}/messages"

    replied = await t.client.post(reply_url, headers=ADMIN_HEADERS, json={"text": "Hi, this is Sam."})
    assert replied.status_code == 201, replied.text
    assert t.sender.accounts == [bistro_account]

    # The notification service picks the same sender for this conversation.
    from app.services.notifications import NotificationService

    async with get_sessionmaker()() as s:
        await set_tenant(s, queued.tenant_id)
        conversation = await s.get(Conversation, queued.conversation_id)
        restaurant = await s.get(Restaurant, uuid.UUID(bistro.restaurant_id))
        assert conversation is not None and restaurant is not None
        notifications = NotificationService(t.sender)
        chosen = await notifications._channel_account(s, restaurant, conversation)
        assert chosen is not None and chosen.sender_account() == bistro_account

        # Even a conversation that somehow points at another tenant's channel account (the
        # foreign key alone does not forbid it) never sends with that tenant's credentials.
        conversation.channel_account_id = uuid.UUID(cafe.channel_id)
        await s.commit()
        chosen = await notifications._channel_account(s, restaurant, conversation)
        assert chosen is not None and chosen.sender_account() == bistro_account  # falls back to its own

    refused = await t.client.post(reply_url, headers=ADMIN_HEADERS, json={"text": "Still Sam."})
    assert refused.status_code == 409
    assert t.sender.accounts == [bistro_account]  # nothing more was sent


# --- AWS Secrets Manager store (boto3 replaced by a stub; AWS is never called) -----------------


class _StubSecretsManager:
    class exceptions:
        class ResourceExistsException(Exception):
            pass

    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}

    def get_secret_value(self, SecretId: str) -> dict[str, str]:
        name = SecretId.rsplit(":secret:", 1)[-1]
        if name not in self.secrets:
            raise KeyError("ResourceNotFoundException")
        return {"SecretString": self.secrets[name]}

    def create_secret(self, Name: str, SecretString: str) -> dict[str, str]:
        if Name in self.secrets:
            raise self.exceptions.ResourceExistsException()
        self.secrets[Name] = SecretString
        return {"ARN": f"arn:aws:secretsmanager:us-east-1:123456789012:secret:{Name}"}

    def put_secret_value(self, SecretId: str, SecretString: str) -> dict[str, str]:
        self.secrets[SecretId] = SecretString
        return {"ARN": f"arn:aws:secretsmanager:us-east-1:123456789012:secret:{SecretId}"}


async def test_aws_secret_store_reads_writes_and_hides_values() -> None:
    from app.integrations.secrets import AwsSecretsManagerStore, DefaultSecretStore

    settings = Settings(_env_file=None, environment="local")  # type: ignore[call-arg]
    store = AwsSecretsManagerStore(settings)
    stub = _StubSecretsManager()
    store._client = stub

    arn = await store.put("pingora/tenants/x/twilio", {"account_sid": "AC1", "auth_token": "first"})
    assert arn.startswith("arn:aws:secretsmanager:")
    assert await store.get(arn) == {"account_sid": "AC1", "auth_token": "first"}
    # Storing again under the same name replaces the value and keeps the reference.
    assert await store.put("pingora/tenants/x/twilio", {"account_sid": "AC1", "auth_token": "second"}) == arn
    assert (await store.get(arn))["auth_token"] == "second"

    with pytest.raises(SecretStoreError, match="KeyError") as missing:
        await store.get("arn:aws:secretsmanager:us-east-1:123456789012:secret:nope")
    assert "second" not in str(missing.value)
    stub.secrets["broken"] = "not json"
    stub.secrets["a-list"] = "[1, 2]"
    for name in ("broken", "a-list"):
        with pytest.raises(SecretStoreError, match="not"):
            await store.get(f"arn:aws:secretsmanager:us-east-1:123456789012:secret:{name}")

    # The default store sends ARNs to AWS and refuses anything that is not a reference.
    default = DefaultSecretStore(settings)
    default._aws = store
    assert (await default.get(arn))["auth_token"] == "second"
    with pytest.raises(SecretStoreError, match="Unsupported"):
        await default.get("just-a-token")
