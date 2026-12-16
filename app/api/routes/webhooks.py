"""WhatsApp webhooks: inbound messages and delivery reports.

Twilio, the default provider, POSTs form-encoded requests to ``/twilio/whatsapp`` (inbound
messages) and ``/twilio/status`` (delivery reports). The Meta Cloud API uses ``/whatsapp``.
Only the provider selected by ``WHATSAPP_PROVIDER`` is served. Each handler verifies the
provider's signature, dedupes by provider message id, stores the inbound message, enqueues
it and answers at once. The AI runs in the background and replies through the provider's
REST API.

Twilio requests are authenticated per account. A request names its Twilio account
(``AccountSid``) and our sender (``To``, or ``From`` on a delivery report). The sender's
channel account says which Twilio account owns it, and the signature must verify with that
account's own auth token. Only then is the message stored, in that channel account's
tenant. A sender without a subaccount (the Twilio Sandbox) belongs to the platform account
from the environment.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Annotated
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import ImmutableMultiDict

from app.ai.safety import mask_pii
from app.api.deps import SettingsDep
from app.channels.types import InboundJob, InboundMessage, ParsedWebhook, StatusUpdate
from app.config import Settings, get_settings
from app.db.session import get_sessionmaker, set_tenant
from app.integrations.twilio import webhook as twilio
from app.integrations.twilio.credentials import (
    CredentialsUnavailable,
    TwilioCredentialResolver,
    TwilioCredentials,
    platform_credentials,
)
from app.integrations.whatsapp.webhook import parse_webhook, verify_signature
from app.logging_config import get_logger
from app.models import ChannelAccount, ChannelType, Message
from app.services import conversations

log = get_logger(__name__)

# WhatsApp caps a text message at 4096 characters. Anything far beyond that is not a real
# customer message, so it is cut here, before masking, moderation or the model touch it.
MAX_INBOUND_TEXT_CHARS = 8000

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])

_FAILED_STATUSES = frozenset({"failed", "undelivered"})

# Finds the channel account for a provider's sender id, or None.
AccountLookup = Callable[[str], Awaitable[ChannelAccount | None]]


def _require_provider(provider: str) -> Callable[[Settings], None]:
    """Serve a webhook route only while its provider is the selected one."""

    def check(settings: SettingsDep) -> None:
        if settings.whatsapp_provider != provider:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"The {provider} WhatsApp provider is not enabled")

    return check


# --- Twilio -----------------------------------------------------------------------------------


def _twiml(body: str = twilio.EMPTY_TWIML) -> Response:
    return Response(content=body, media_type=twilio.TWIML_MEDIA_TYPE)


async def _twilio_request(
    request: Request, settings: Settings, public_url: str
) -> tuple[ParsedWebhook, ChannelAccount | None]:
    """Read, authenticate and parse one Twilio request.

    Returns the parsed request and the channel account it was verified for (None when our
    sender is not connected to any restaurant; such a request is acknowledged and dropped).
    """
    # Twilio posts application/x-www-form-urlencoded; parsed here without python-multipart.
    try:
        fields = parse_qsl((await request.body()).decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid form body") from exc
    form: ImmutableMultiDict[str, str] = ImmutableMultiDict(fields)

    # Unverified so far: these two fields only select whose credentials must have signed.
    claimed_sid = form.get("AccountSid") or ""
    number = twilio.business_number(form)
    account = await _account_for(number) if number else None

    if account is not None and account.provider_account_sid and account.provider_account_sid != claimed_sid:
        # Our sender belongs to one Twilio subaccount; no other account may speak for it.
        log.warning("twilio.account_mismatch", channel_account_external_id=account.external_id)
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Unknown Twilio account")

    if settings.twilio_verify_signature:
        url = public_url or str(request.url)
        signature = request.headers.get(twilio.SIGNATURE_HEADER)
        await _verify_twilio_signature(request, settings, form, url, signature, claimed_sid, account)

    try:
        parsed = twilio.parse_form(form)
    except twilio.TwilioPayloadError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if not parsed.messages and not parsed.statuses:
        log.warning("twilio.unsupported_address", message_sid=form.get("MessageSid"))
    return parsed, account


async def _verify_twilio_signature(
    request: Request,
    settings: Settings,
    form: ImmutableMultiDict[str, str],
    url: str,
    signature: str | None,
    claimed_sid: str,
    account: ChannelAccount | None,
) -> None:
    """Raise 403 unless the request was signed by the Twilio account that owns our sender."""
    resolver: TwilioCredentialResolver = request.app.state.twilio_credentials

    if account is not None and account.provider_account_sid:
        # A restaurant's own subaccount: only that subaccount's auth token is accepted.
        sender = account.sender_account()
        try:
            credentials = await resolver.for_account(sender)
            valid = twilio.verify_signature(credentials.auth_token, url, form, signature)
            if not valid and signature:
                # The token may have been rotated since it was cached: read it again, once.
                rotated = await resolver.for_account(sender, refresh=True)
                valid = rotated != credentials and twilio.verify_signature(rotated.auth_token, url, form, signature)
        except CredentialsUnavailable as exc:
            # Not the caller's fault and not proof of anything: fail closed, and let it be retried.
            log.error("twilio.credentials_unavailable", channel_account_id=str(account.id), reason=str(exc))
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "Twilio credentials are unavailable for this sender"
            ) from exc
        if not valid:
            log.warning("twilio.signature_invalid", url=url, channel_account_id=str(account.id))
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid Twilio signature")
        return

    # The platform's own account: the Sandbox, senders connected before subaccounts, and
    # requests for a number that is not connected at all.
    platform: TwilioCredentials | None = platform_credentials(settings)
    if platform is None:
        # Placeholder or missing credentials are public knowledge: a signature made
        # with them proves nothing, so no request is accepted until real ones are set.
        log.warning("twilio.not_configured")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Twilio credentials are not configured")
    if not twilio.verify_signature(platform.auth_token, url, form, signature):
        # The usual cause is a URL that differs from the one configured in Twilio.
        log.warning("twilio.signature_invalid", url=url)
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid Twilio signature")
    # The signature proves the request was signed with the platform auth token; the account
    # in the payload must be the one that token belongs to.
    if claimed_sid != platform.account_sid:
        log.warning("twilio.account_mismatch")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Unknown Twilio account")


def _only(account: ChannelAccount | None) -> AccountLookup:
    """A lookup that knows one account: the one the request was authenticated for.

    A Twilio request is never routed by its sender number alone, so nothing in it can
    reach a channel account other than the one whose credentials signed it.
    """

    async def lookup(external_id: str) -> ChannelAccount | None:
        return account if account is not None and account.external_id == external_id else None

    return lookup


@router.post("/twilio/whatsapp", dependencies=[Depends(_require_provider("twilio"))])
async def receive_twilio_whatsapp(request: Request, settings: SettingsDep) -> Response:
    """Inbound WhatsApp messages from Twilio ("When a message comes in")."""
    parsed, account = await _twilio_request(request, settings, settings.twilio_webhook_url)
    if settings.twilio_connectivity_test_reply and parsed.messages:
        # Connectivity test: prove the signed round trip with an inline TwiML reply.
        log.info("twilio.connectivity_test", message_sid=parsed.messages[0].channel_message_id)
        return _twiml(twilio.message_twiml(settings.twilio_connectivity_test_reply))
    await _dispatch(request, parsed, _only(account))
    # 200 with empty TwiML once the message is stored: the reply goes out through the REST API.
    return _twiml()


@router.post("/twilio/status", dependencies=[Depends(_require_provider("twilio"))])
async def receive_twilio_status(request: Request, settings: SettingsDep) -> Response:
    """Delivery reports from Twilio (the StatusCallback of the messages we send)."""
    parsed, account = await _twilio_request(request, settings, settings.twilio_status_callback_url)
    if parsed.messages:
        log.warning("twilio.message_on_status_endpoint", message_sid=parsed.messages[0].channel_message_id)
    for status_update in parsed.statuses:
        await _record_status(status_update, _only(account))
    return _twiml()


# --- Meta Cloud API -----------------------------------------------------------------------------


@router.get("/whatsapp", response_class=Response, dependencies=[Depends(_require_provider("meta"))])
async def verify_whatsapp(
    settings: SettingsDep,
    hub_mode: Annotated[str | None, Query(alias="hub.mode")] = None,
    hub_verify_token: Annotated[str | None, Query(alias="hub.verify_token")] = None,
    hub_challenge: Annotated[str | None, Query(alias="hub.challenge")] = None,
) -> Response:
    """Meta's subscription handshake: echo hub.challenge when the verify token matches."""
    expected = settings.whatsapp_verify_token.get_secret_value()
    if hub_mode == "subscribe" and expected and hub_verify_token == expected and hub_challenge:
        return Response(content=hub_challenge, media_type="text/plain")
    raise HTTPException(status.HTTP_403_FORBIDDEN, "Verification failed")


@router.post("/whatsapp", dependencies=[Depends(_require_provider("meta"))])
async def receive_whatsapp(request: Request, settings: SettingsDep) -> dict[str, bool]:
    body = await request.body()
    if settings.whatsapp_verify_signature and not verify_signature(
        settings.whatsapp_app_secret.get_secret_value(), body, request.headers.get("X-Hub-Signature-256")
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid signature")
    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid JSON") from exc

    await _dispatch(request, parse_webhook(payload), _account_for)
    # Always 200 once the signature is valid: Meta retries anything else.
    return {"ok": True}


# --- Shared ingestion ---------------------------------------------------------------------------


async def _dispatch(request: Request, parsed: ParsedWebhook, lookup: AccountLookup) -> None:
    queue = request.app.state.inbound_queue
    for message in parsed.messages:
        job = await _ingest(message, lookup)
        if job is not None:
            await queue.enqueue(job)
    for status_update in parsed.statuses:
        await _record_status(status_update, lookup)


async def _account_for(external_id: str) -> ChannelAccount | None:
    async with get_sessionmaker()() as session:
        return await session.scalar(
            select(ChannelAccount).where(
                ChannelAccount.channel == ChannelType.WHATSAPP,
                ChannelAccount.external_id == external_id,
                ChannelAccount.status == "active",
            )
        )


async def _ingest(message: InboundMessage, lookup: AccountLookup) -> InboundJob | None:
    """Store one inbound message exactly once and return the job to enqueue for it."""
    account = await lookup(message.channel_account_external_id)
    if account is None:
        log.warning("webhook.unknown_channel_account", channel_account_external_id=message.channel_account_external_id)
        return None
    try:
        return await _store_inbound(account, message)
    except IntegrityError:
        # Customers are upserted atomically, so the one constraint an inbound message can
        # hit is unique (tenant_id, channel_message_id): the provider delivered a message
        # we already have. Acknowledge it and do nothing. Anything else is a real error.
        if not await _already_stored(account, message.channel_message_id):
            raise
        log.info("webhook.duplicate", channel_message_id=message.channel_message_id)
        return None


async def _store_inbound(account: ChannelAccount, message: InboundMessage) -> InboundJob:
    text, raw = message.text, message.raw
    if len(text) > MAX_INBOUND_TEXT_CHARS:
        # Cap before any processing (masking, moderation, the model) sees the text. The raw
        # payload repeats the full body, so it is not kept for such a message.
        log.warning(
            "webhook.text_truncated",
            channel_message_id=message.channel_message_id,
            length=len(text),
            limit=MAX_INBOUND_TEXT_CHARS,
        )
        text = text[:MAX_INBOUND_TEXT_CHARS]
        raw = None
    async with get_sessionmaker()() as session:
        await set_tenant(session, account.tenant_id)
        customer = await conversations.upsert_customer(
            session, account.tenant_id, wa_id=message.sender_id, name=message.sender_name
        )
        conversation = await conversations.get_or_open_conversation(
            session,
            tenant_id=account.tenant_id,
            restaurant_id=account.restaurant_id,
            customer=customer,
            channel=message.channel,
            channel_account_id=account.id,
        )
        # Flush first so the only thing that can fail below is the message insert itself.
        await session.flush()
        settings = get_settings()
        row = conversations.record_inbound(
            session,
            conversation,
            # Stored masked: nothing downstream needs a phone number or email from free text.
            text=mask_pii(text)[0] if settings.pii_masking_enabled else text,
            kind=message.kind,
            channel_message_id=message.channel_message_id,
            raw=raw if settings.store_raw_webhook_payloads else None,
        )
        await session.commit()
        return InboundJob(tenant_id=account.tenant_id, conversation_id=conversation.id, message_id=row.id)


async def _already_stored(account: ChannelAccount, channel_message_id: str) -> bool:
    async with get_sessionmaker()() as session:
        await set_tenant(session, account.tenant_id)
        found = await session.scalar(
            select(Message.id).where(
                Message.tenant_id == account.tenant_id, Message.channel_message_id == channel_message_id
            )
        )
        return found is not None


async def _record_status(update_: StatusUpdate, lookup: AccountLookup) -> None:
    account = await lookup(update_.channel_account_external_id)
    if account is None or not update_.channel_message_id:
        return
    if update_.status in _FAILED_STATUSES:
        log.warning(
            "webhook.delivery_failed",
            channel_message_id=update_.channel_message_id,
            status=update_.status,
            error_code=update_.error_code,
        )
    async with get_sessionmaker()() as session:
        await set_tenant(session, account.tenant_id)
        await conversations.record_delivery_status(
            session, account.tenant_id, channel_message_id=update_.channel_message_id, status=update_.status
        )
        await session.commit()
