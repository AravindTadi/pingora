"""Channel-neutral message shapes. Adapters (WhatsApp today; web chat, SMS later) convert
to and from these, so nothing behind the adapter knows which channel a customer used."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Literal, Protocol

InboundKind = Literal["text", "button", "list", "location", "audio", "image", "unsupported"]


@dataclass(frozen=True)
class InboundMessage:
    channel: str
    channel_account_external_id: str  # e.g. WhatsApp phone_number_id that received it
    channel_message_id: str
    sender_id: str  # e.g. WhatsApp wa_id
    sender_name: str | None
    kind: InboundKind
    text: str  # normalized: button replies arrive as "[button:confirm_order] Confirm"
    payload_id: str | None = None  # button / list reply id
    raw: dict | None = None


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
    async def send(self, *, account_external_id: str, recipient_id: str, message: OutboundMessage) -> SendResult: ...

    async def send_template(
        self, *, account_external_id: str, recipient_id: str, template_name: str, language: str, params: list[str]
    ) -> SendResult: ...

    async def mark_read(self, *, account_external_id: str, channel_message_id: str) -> None: ...


@dataclass(frozen=True)
class InboundJob:
    """What goes on the inbound queue: enough to load everything else from the database."""

    tenant_id: uuid.UUID
    conversation_id: uuid.UUID
    message_id: uuid.UUID
