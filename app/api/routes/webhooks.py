"""WhatsApp webhooks: verification handshakes and inbound messages.

Both Meta Cloud and Twilio POST here. Each handler verifies its own signature scheme,
dedupes by provider message id, persists the inbound message, enqueues it and returns
200 quickly. The AI runs in the background.
"""

from __future__ import annotations

import json
from typing import Annotated
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.ai.safety import mask_pii
from app.api.deps import SettingsDep
from app.channels.types import InboundJob, InboundMessage
from app.config import get_settings
from app.db.session import get_sessionmaker, set_tenant
from app.integrations.twilio.webhook import parse_form as parse_twilio_form
from app.integrations.twilio.webhook import verify_signature as verify_twilio_signature
from app.integrations.whatsapp.webhook import StatusUpdate, parse_webhook, verify_signature
from app.logging_config import get_logger
from app.models import ChannelAccount, ChannelType, Message
from app.services import conversations

log = get_logger(__name__)
router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])


@router.get("/whatsapp", response_class=Response)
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


@router.post("/whatsapp")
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

    parsed = parse_webhook(payload)
    queue = request.app.state.inbound_queue
    for message in parsed.messages:
        job = await _ingest(message)
        if job is not None:
            await queue.enqueue(job)
    for status_update in parsed.statuses:
        await _record_status(status_update)
    # Always 200 once the signature is valid: Meta retries anything else.
    return {"ok": True}


@router.post("/twilio")
async def receive_twilio(request: Request, settings: SettingsDep) -> dict[str, bool]:
    # Twilio posts application/x-www-form-urlencoded; parse without python-multipart.
    body = await request.body()
    form: dict[str, str] = dict(parse_qsl(body.decode("utf-8"), keep_blank_values=True))
    if settings.twilio_verify_signature:
        url = settings.twilio_webhook_url or str(request.url)
        ok = verify_twilio_signature(
            settings.twilio_auth_token.get_secret_value(),
            url,
            form,
            request.headers.get("X-Twilio-Signature"),
        )
        if not ok:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid Twilio signature")

    parsed = parse_twilio_form(form)
    queue = request.app.state.inbound_queue
    for message in parsed.messages:
        job = await _ingest(message)
        if job is not None:
            await queue.enqueue(job)
    for status_update in parsed.statuses:
        await _record_status(status_update)
    return {"ok": True}


async def _account_for(external_id: str) -> ChannelAccount | None:
    async with get_sessionmaker()() as session:
        return await session.scalar(
            select(ChannelAccount).where(
                ChannelAccount.channel == ChannelType.WHATSAPP,
                ChannelAccount.external_id == external_id,
                ChannelAccount.status == "active",
            )
        )


async def _ingest(message: InboundMessage) -> InboundJob | None:
    account = await _account_for(message.channel_account_external_id)
    if account is None:
        log.warning("webhook.unknown_phone_number_id", phone_number_id=message.channel_account_external_id)
        return None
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
        settings = get_settings()
        row = conversations.record_inbound(
            session,
            conversation,
            # Stored masked: nothing downstream needs a phone number or email from free text.
            text=mask_pii(message.text)[0] if settings.pii_masking_enabled else message.text,
            kind=message.kind,
            channel_message_id=message.channel_message_id,
            raw=message.raw if settings.store_raw_webhook_payloads else None,
        )
        try:
            await session.commit()
        except IntegrityError:
            # Meta retried a message we already stored (unique tenant_id + channel_message_id).
            await session.rollback()
            log.info("webhook.duplicate", channel_message_id=message.channel_message_id)
            return None
        return InboundJob(tenant_id=account.tenant_id, conversation_id=conversation.id, message_id=row.id)


async def _record_status(update_: StatusUpdate) -> None:
    account = await _account_for(update_.phone_number_id)
    if account is None or not update_.channel_message_id:
        return
    async with get_sessionmaker()() as session:
        await set_tenant(session, account.tenant_id)
        await session.execute(
            update(Message)
            .where(Message.tenant_id == account.tenant_id, Message.channel_message_id == update_.channel_message_id)
            .values(delivery_status=update_.status)
        )
        await session.commit()
