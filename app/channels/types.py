"""Channel-neutral message shapes. Provider adapters (WhatsApp through Twilio or the Meta
Cloud API today; web chat, SMS later) convert to and from these, so nothing behind the
adapter knows which channel or provider a customer used."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Literal, Protocol

InboundKind = Literal["text", "button", "list", "location", "audio", "image", "unsupported"]


@dataclass(frozen=True)
class InboundMessage:
    channel: str
    # The business number that received it, as stored in ChannelAccount.external_id:
    # the sender's digits for Twilio, the phone_number_id for the Meta Cloud API.
    channel_account_external_id: str
    channel_message_id: str  # provider message id (Twilio MessageSid, Meta wamid)
    sender_id: str  # the customer's WhatsApp id: digits with country code
    sender_name: str | None
    kind: InboundKind
    text: str  # normalized: button replies arrive as "[button:confirm_order] Confirm"
    payload_id: str | None = None  # button / list reply id
    raw: dict | None = None


@dataclass(frozen=True)
class StatusUpdate:
    """A delivery report for a message we sent."""

    channel_account_external_id: str
    channel_message_id: str
    status: str  # queued | sent | delivered | read | failed | undelivered ...
    recipient_id: str | None = None
    error_code: str | None = None  # provider error code on failed / undelivered


@dataclass
class ParsedWebhook:
    messages: list[InboundMessage] = field(default_factory=list)
    statuses: list[StatusUpdate] = field(default_factory=list)


@dataclass(frozen=True)
class SenderAccount:
    """The business number a message is sent from, and whose credentials send it.

    ``provider_account_id`` is the Twilio subaccount SID that owns the number and
    ``credentials_ref`` points at that subaccount's credentials in the secret store.
    Both are None for a number on the platform's own provider account (the Twilio
    Sandbox, or the single Meta access token).
    """

    external_id: str
    provider_account_id: str | None = None
    credentials_ref: str | None = None


@dataclass(frozen=True)
class Button:
    id: str
    title: str  # WhatsApp limit: 20 characters


@dataclass
class OutboundMessage:
    text: str
    buttons: list[Button] = field(default_factory=list)  # WhatsApp limit: 3 reply buttons


@dataclass(frozen=True)
class SendResult:
    channel_message_id: str | None
    ok: bool
    error: str | None = None


class ChannelSender(Protocol):
    """Sends on behalf of one restaurant's number. ``account`` is required on every call
    so no message can go out with another tenant's (or the platform's) credentials by default."""

    async def send(self, *, account: SenderAccount, recipient_id: str, message: OutboundMessage) -> SendResult: ...

    async def send_template(
        self, *, account: SenderAccount, recipient_id: str, template_name: str, language: str, params: list[str]
    ) -> SendResult: ...

    async def mark_read(self, *, account: SenderAccount, channel_message_id: str) -> None: ...


@dataclass(frozen=True)
class InboundJob:
    """What goes on the inbound queue: enough to load everything else from the database."""

    tenant_id: uuid.UUID
    conversation_id: uuid.UUID
    message_id: uuid.UUID
