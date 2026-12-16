"""WhatsApp onboarding: a Twilio subaccount per tenant, its credentials in the secret store,
a sender registered inside it.

MOCKED: Twilio's Accounts and Senders APIs are an httpx mock transport, and the secret
store is in memory. Nothing here proves that Twilio accepts these requests; that needs an
approved Tech Provider account.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.ai.fake_llm import ScriptedLLM, text_response
from app.config import Settings, get_settings
from app.db.session import get_sessionmaker
from app.integrations.twilio.credentials import TwilioCredentialResolver, TwilioCredentials
from app.integrations.twilio.provisioning import TwilioProvisioningClient, TwilioProvisioningError
from app.main import create_app
from app.models import ChannelAccount
from app.services.onboarding import TwilioSubaccountOnboarding
from tests.conftest import (
    ADMIN_HEADERS,
    InMemorySecretStore,
    RecordingSender,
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
    STATUS_URL,
    _drain,
    _inbound,
    _post_signed,
    _sid,
    _wa_id,
)

PARENT_AUTH = httpx.BasicAuth(ACCOUNT_SID, AUTH_TOKEN)._auth_header


@dataclass
class FakeTwilio:
    """Twilio's provisioning endpoints, as far as onboarding uses them."""

    subaccounts: dict[str, str] = field(default_factory=dict)  # SID -> auth token
    senders: list[dict[str, Any]] = field(default_factory=list)
    requests: list[tuple[str, str]] = field(default_factory=list)  # (host + path, authorization)
    fail_senders: int = 0  # answer this many sender registrations with an error first
    fail_subaccounts: bool = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.url.host + request.url.path, request.headers["authorization"]))
        if request.url.host == "api.twilio.com" and request.url.path == "/2010-04-01/Accounts.json":
            if request.headers["authorization"] != PARENT_AUTH:
                return httpx.Response(401, json={"code": 20003, "message": "Authenticate"})
            if self.fail_subaccounts:
                return httpx.Response(400, json={"code": 20429, "message": "Too many subaccounts"})
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            sid, token = new_account_sid(), f"sub-token-{uuid.uuid4().hex}"
            self.subaccounts[sid] = token
            return httpx.Response(
                201,
                json={
                    "sid": sid,
                    "auth_token": token,
                    "friendly_name": form["FriendlyName"],
                    "owner_account_sid": ACCOUNT_SID,
                    "status": "active",
                    "type": "Full",
                },
            )
        if request.url.host == "messaging.twilio.com" and request.url.path == "/v2/Channels/Senders":
            owner = next(
                (
                    sid
                    for sid, token in self.subaccounts.items()
                    if request.headers["authorization"] == httpx.BasicAuth(sid, token)._auth_header
                ),
                None,
            )
            if owner is None:
                return httpx.Response(401, json={"code": 20003, "message": "Authenticate"})
            if self.fail_senders:
                self.fail_senders -= 1
                return httpx.Response(400, json={"code": 63100, "message": "Invalid WABA"})
            self.senders.append({"account_sid": owner, **json.loads(request.content)})
            return httpx.Response(201, json={"sid": "XE" + uuid.uuid4().hex, "status": "CREATING"})
        return httpx.Response(404, json={"message": "not mocked"})

    def count(self, suffix: str) -> int:
        return sum(1 for url, _ in self.requests if url.endswith(suffix))


@dataclass
class OnboardingHarness:
    client: httpx.AsyncClient
    app: Any
    llm: ScriptedLLM
    sender: RecordingSender
    secrets: InMemorySecretStore
    twilio: FakeTwilio

    async def onboard(self, restaurant_id: str, number: str, **overrides: Any) -> httpx.Response:
        body = {"phone_number": f"+{number}", "waba_id": "104857600001", "display_name": "Bistro B", **overrides}
        return await self.client.post(
            f"/v1/restaurants/{restaurant_id}/channels/whatsapp/onboard", headers=ADMIN_HEADERS, json=body
        )


def _service(settings: Settings, twilio: FakeTwilio, secrets: InMemorySecretStore) -> TwilioSubaccountOnboarding:
    http = httpx.AsyncClient(transport=httpx.MockTransport(twilio))
    return TwilioSubaccountOnboarding(
        settings, TwilioProvisioningClient(settings, http=http), secrets, TwilioCredentialResolver(settings, secrets)
    )


@pytest_asyncio.fixture
async def onboarding(engine_ready: None) -> AsyncIterator[OnboardingHarness]:
    settings = get_settings()
    llm, sender, secrets, twilio = ScriptedLLM(), RecordingSender(), InMemorySecretStore(), FakeTwilio()
    app = create_app(
        settings, llm=llm, sender=sender, secret_store=secrets, onboarding=_service(settings, twilio, secrets)
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield OnboardingHarness(client, app, llm, sender, secrets, twilio)


async def _channel(channel_id: str) -> ChannelAccount:
    async with get_sessionmaker()() as s:
        row = await s.get(ChannelAccount, uuid.UUID(channel_id))
        assert row is not None
        return row


# --- The whole flow ----------------------------------------------------------------------------


async def test_onboarding_creates_a_subaccount_stores_its_credentials_and_registers_the_sender(
    onboarding: OnboardingHarness,
) -> None:
    h = onboarding
    tenant_id, restaurant_id = await create_tenant(h.client, "Bistro B")
    number = new_number()

    response = await h.onboard(restaurant_id, number, display_phone="+1 737-555-0100")
    assert response.status_code == 200, response.text
    body = response.json()
    ((sid, token),) = h.twilio.subaccounts.items()
    assert body["status"] == "active" and body["external_id"] == number
    assert body["provider_account_sid"] == sid
    assert body["provider_metadata"]["waba_id"] == "104857600001"
    assert body["provider_metadata"]["sender_status"] == "CREATING"
    assert body["provider_metadata"]["sender_sid"].startswith("XE")
    assert token not in response.text and "credentials_secret_arn" not in body

    # The subaccount was created with the platform (parent) credentials, the sender with the
    # subaccount's own, and the webhooks point at this application.
    assert h.twilio.requests == [
        ("api.twilio.com/2010-04-01/Accounts.json", PARENT_AUTH),
        ("messaging.twilio.com/v2/Channels/Senders", httpx.BasicAuth(sid, token)._auth_header),
    ]
    assert h.twilio.senders == [
        {
            "account_sid": sid,
            "sender_id": f"whatsapp:+{number}",
            "configuration": {"waba_id": "104857600001"},
            "profile": {"name": "Bistro B"},
            "webhook": {
                "callback_url": INBOUND_URL,
                "callback_method": "POST",
                "status_callback_url": STATUS_URL,
                "status_callback_method": "POST",
            },
        }
    ]
    # The auth token is in the secret store and only its reference is in the database.
    row = await _channel(body["id"])
    assert row.credentials_secret_arn == InMemorySecretStore.ref(f"pingora/tenants/{tenant_id}/twilio")
    assert h.secrets.values[row.credentials_secret_arn] == {"account_sid": sid, "auth_token": token}
    assert str(row.tenant_id) == tenant_id and str(row.restaurant_id) == restaurant_id

    # From here on the messaging path needs nothing from onboarding: a webhook signed with the
    # new subaccount's token is accepted and answered from the new number.
    wa_id = _wa_id()
    fields = _inbound(wa_id, _sid(), "hello") | {"AccountSid": sid, "To": f"whatsapp:+{number}"}
    assert (await _post_signed(h.client, INBOUND_PATH, INBOUND_URL, fields, token=token)).status_code == 200
    h.llm.queue(text_response("Welcome!"))
    (job,) = await _drain(h.app)
    assert str(job.tenant_id) == tenant_id
    assert [(a.external_id, a.provider_account_id) for a in h.sender.accounts] == [(number, sid)]


async def test_further_numbers_of_a_tenant_reuse_its_subaccount(onboarding: OnboardingHarness) -> None:
    h = onboarding
    tenant_id, first_restaurant = await create_tenant(h.client, "Bistro B")
    second_restaurant = (
        await h.client.post(
            "/v1/restaurants",
            headers=ADMIN_HEADERS,
            json={"tenant_id": tenant_id, "name": "Bistro B Uptown", "slug": f"t-{uuid.uuid4().hex[:12]}"},
        )
    ).json()["id"]
    _, other_tenants_restaurant = await create_tenant(h.client, "Cafe C")

    first = (await h.onboard(first_restaurant, new_number())).json()
    second = (await h.onboard(second_restaurant, new_number())).json()
    other = (await h.onboard(other_tenants_restaurant, new_number(), display_name="Cafe C")).json()

    assert first["provider_account_sid"] == second["provider_account_sid"]  # one subaccount per tenant
    assert other["provider_account_sid"] != first["provider_account_sid"]  # and never shared between tenants
    assert h.twilio.count("/Accounts.json") == 2 and h.twilio.count("/Channels/Senders") == 3
    assert len(h.secrets.values) == 2
    assert {s["account_sid"] for s in h.twilio.senders[:2]} == {first["provider_account_sid"]}


async def test_onboarding_is_idempotent(onboarding: OnboardingHarness) -> None:
    h = onboarding
    _, restaurant_id = await create_tenant(h.client, "Bistro B")
    number = new_number()
    first = await h.onboard(restaurant_id, number)
    again = await h.onboard(restaurant_id, number)
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json()
    assert h.twilio.count("/Accounts.json") == 1 and h.twilio.count("/Channels/Senders") == 1

    # The same number cannot be onboarded for another restaurant, of any tenant.
    _, elsewhere = await create_tenant(h.client, "Cafe C")
    taken = await h.onboard(elsewhere, number)
    assert taken.status_code == 409
    assert h.twilio.count("/Accounts.json") == 1  # refused before anything was created at Twilio


# --- Failures ----------------------------------------------------------------------------------


async def test_failed_sender_registration_leaves_a_pending_number_that_a_retry_completes(
    onboarding: OnboardingHarness,
) -> None:
    h = onboarding
    _, restaurant_id = await create_tenant(h.client, "Bistro B")
    number = new_number()
    h.twilio.fail_senders = 1

    failed = await h.onboard(restaurant_id, number)
    assert failed.status_code == 502
    detail = failed.json()["detail"]
    assert detail["error"] == "ONBOARDING_FAILED" and "63100" in detail["message"]
    ((sid, token),) = h.twilio.subaccounts.items()
    pending = await _channel(detail["channel_account_id"])
    # The subaccount exists at Twilio, so it is remembered, together with its credentials.
    assert pending.status == "pending" and pending.provider_account_sid == sid
    assert h.secrets.values[pending.credentials_secret_arn or ""]["auth_token"] == token
    assert "sender_sid" not in pending.provider_metadata

    # A pending number is not routed: nothing is accepted for it yet.
    fields = _inbound(_wa_id(), _sid(), "hello") | {"AccountSid": sid, "To": f"whatsapp:+{number}"}
    assert (await _post_signed(h.client, INBOUND_PATH, INBOUND_URL, fields, token=token)).status_code == 403

    retried = await h.onboard(restaurant_id, number)
    assert retried.status_code == 200 and retried.json()["status"] == "active"
    assert retried.json()["id"] == str(pending.id)
    assert h.twilio.count("/Accounts.json") == 1  # no second subaccount
    assert (await _post_signed(h.client, INBOUND_PATH, INBOUND_URL, fields, token=token)).status_code == 200
    await _drain_queue(h.app)


async def _drain_queue(app: Any) -> None:
    queue = app.state.inbound_queue._queue
    while queue.qsize():
        queue.get_nowait()


async def test_nothing_is_saved_when_the_subaccount_cannot_be_created(onboarding: OnboardingHarness) -> None:
    h = onboarding
    _, restaurant_id = await create_tenant(h.client, "Bistro B")
    number = new_number()
    h.twilio.fail_subaccounts = True
    failed = await h.onboard(restaurant_id, number)
    assert failed.status_code == 502 and "20429" in failed.json()["detail"]["message"]
    assert h.secrets.values == {} and h.twilio.count("/Channels/Senders") == 0
    async with get_sessionmaker()() as s:
        assert await s.scalar(select(ChannelAccount).where(ChannelAccount.external_id == number)) is None


async def test_subaccount_without_stored_credentials_is_reported_not_used(onboarding: OnboardingHarness) -> None:
    h = onboarding
    _, restaurant_id = await create_tenant(h.client, "Bistro B")
    number = new_number()
    h.secrets.fail_writes = True
    failed = await h.onboard(restaurant_id, number)
    assert failed.status_code == 502
    detail = failed.json()["detail"]
    # The operator is told which subaccount now exists without credentials on our side.
    assert detail["provider_account_sid"] in h.twilio.subaccounts
    assert h.twilio.subaccounts[detail["provider_account_sid"]] not in failed.text  # but never its token
    assert h.twilio.count("/Channels/Senders") == 0
    async with get_sessionmaker()() as s:
        assert await s.scalar(select(ChannelAccount).where(ChannelAccount.external_id == number)) is None


async def test_onboarding_needs_platform_credentials_and_public_webhook_urls(engine_ready: None) -> None:
    secrets, twilio = InMemorySecretStore(), FakeTwilio()
    async with get_sessionmaker()() as s:
        restaurant = await _any_restaurant(s)
        for update in (
            {"twilio_account_sid": "ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"},  # the placeholder from .env.example
            {"twilio_webhook_url": ""},
            {"twilio_status_callback_url": ""},
        ):
            service = _service(get_settings().model_copy(update=update), twilio, secrets)
            with pytest.raises(Exception, match="must be set"):
                await service.onboard(s, restaurant, _request())
            await service.aclose()
    assert twilio.requests == []


async def _any_restaurant(session: Any) -> Any:
    from app.models import Restaurant

    return await session.scalar(select(Restaurant).where(Restaurant.slug == "maple-street-grill"))


def _request() -> Any:
    from app.services.onboarding import SenderRequest

    return SenderRequest(phone_number=new_number(), waba_id="104857600001", display_name="Bistro B")


async def test_onboard_request_is_validated(onboarding: OnboardingHarness) -> None:
    h = onboarding
    _, restaurant_id = await create_tenant(h.client, "Bistro B")
    assert (await h.onboard(restaurant_id, "12")).status_code == 422  # not a phone number
    assert (await h.onboard(restaurant_id, new_number(), waba_id="not-digits")).status_code == 422
    assert (await h.onboard(restaurant_id, new_number(), display_name="")).status_code == 422
    assert (await h.onboard(str(uuid.uuid4()), new_number())).status_code == 404
    unauthenticated = await h.client.post(
        f"/v1/restaurants/{restaurant_id}/channels/whatsapp/onboard",
        json={"phone_number": f"+{new_number()}", "waba_id": "104857600001", "display_name": "Bistro B"},
    )
    assert unauthenticated.status_code == 401
    assert h.twilio.requests == []


async def test_a_sender_connected_by_hand_and_onboarding_share_the_subaccount(onboarding: OnboardingHarness) -> None:
    """A tenant whose subaccount an operator connected by hand gets its next number in it."""
    h = onboarding
    by_hand = await create_subaccount_tenant(h.client, h.secrets, "Bistro B")
    h.twilio.subaccounts[by_hand.account_sid] = by_hand.auth_token  # Twilio knows this subaccount too

    response = await h.onboard(by_hand.restaurant_id, new_number())
    assert response.status_code == 200, response.text
    assert response.json()["provider_account_sid"] == by_hand.account_sid
    assert h.twilio.count("/Accounts.json") == 0
    assert h.twilio.senders[0]["account_sid"] == by_hand.account_sid


# --- The provisioning client on its own --------------------------------------------------------


async def test_provisioning_client_reports_twilio_errors_without_credentials() -> None:
    settings = get_settings()

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": 20003, "message": "Authentication Error - invalid username"})

    client = TwilioProvisioningClient(settings, http=httpx.AsyncClient(transport=httpx.MockTransport(refuse)))
    with pytest.raises(TwilioProvisioningError) as refused:
        await client.create_subaccount("Bistro B")
    assert refused.value.status == 401 and refused.value.code == 20003
    assert AUTH_TOKEN not in str(refused.value)

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    offline = TwilioProvisioningClient(settings, http=httpx.AsyncClient(transport=httpx.MockTransport(unreachable)))
    with pytest.raises(TwilioProvisioningError, match="Could not reach Twilio"):
        await offline.register_whatsapp_sender(
            TwilioCredentials(new_account_sid(), "sub-token"),
            phone_number="15125550142",
            waba_id="1",
            display_name="x",
            callback_url=INBOUND_URL,
            status_callback_url=STATUS_URL,
        )

    def incomplete(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"sid": new_account_sid()})  # no auth_token

    broken = TwilioProvisioningClient(settings, http=httpx.AsyncClient(transport=httpx.MockTransport(incomplete)))
    with pytest.raises(TwilioProvisioningError, match="without a SID or auth token"):
        await broken.create_subaccount("Bistro B")

    unconfigured = Settings(_env_file=None, twilio_account_sid="", twilio_auth_token="")  # type: ignore[call-arg]
    with pytest.raises(TwilioProvisioningError, match="not configured"):
        await TwilioProvisioningClient(unconfigured).create_subaccount("Bistro B")
