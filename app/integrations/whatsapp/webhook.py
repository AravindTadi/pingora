"""Parsing and verification of WhatsApp Cloud API webhooks."""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Any

from app.channels.types import InboundMessage


def verify_signature(app_secret: str, body: bytes, header_value: str | None) -> bool:
    """Validate X-Hub-Signature-256 (HMAC-SHA256 of the raw body with the app secret)."""
    if not header_value or not header_value.startswith("sha256=") or not app_secret:
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header_value.removeprefix("sha256="))


@dataclass(frozen=True)
class StatusUpdate:
    phone_number_id: str
    channel_message_id: str
    status: str  # sent | delivered | read | failed
    recipient_id: str | None


@dataclass
class ParsedWebhook:
    messages: list[InboundMessage]
    statuses: list[StatusUpdate]


def _normalize(message: dict[str, Any]) -> tuple[str, str, str | None]:
    """Return (kind, text, payload_id) for one WhatsApp message object."""
    mtype = message.get("type")
    if mtype == "text":
        return "text", message.get("text", {}).get("body", ""), None
    if mtype == "interactive":
        interactive = message.get("interactive", {})
        if interactive.get("type") == "button_reply":
            reply = interactive.get("button_reply", {})
            return "button", f"[button:{reply.get('id')}] {reply.get('title', '')}".strip(), reply.get("id")
        if interactive.get("type") == "list_reply":
            reply = interactive.get("list_reply", {})
            return "list", f"[list:{reply.get('id')}] {reply.get('title', '')}".strip(), reply.get("id")
    if mtype == "button":  # quick-reply button on a template message
        button = message.get("button", {})
        return "button", f"[button:{button.get('payload')}] {button.get('text', '')}".strip(), button.get("payload")
    if mtype == "location":
        loc = message.get("location", {})
        return "location", f"[location] {loc.get('name') or ''} {loc.get('address') or ''}".strip(), None
    if mtype == "audio":
        return "audio", "[voice note]", None
    if mtype == "image":
        caption = message.get("image", {}).get("caption", "")
        return "image", f"[image] {caption}".strip(), None
    return "unsupported", f"[unsupported message type: {mtype}]", None


def parse_webhook(body: dict[str, Any]) -> ParsedWebhook:
    messages: list[InboundMessage] = []
    statuses: list[StatusUpdate] = []
    if body.get("object") != "whatsapp_business_account":
        return ParsedWebhook(messages, statuses)
    for entry in body.get("entry", []):
        for change in entry.get("changes", []):
            if change.get("field") != "messages":
                continue
            value = change.get("value", {})
            phone_number_id = value.get("metadata", {}).get("phone_number_id", "")
            names = {c.get("wa_id"): c.get("profile", {}).get("name") for c in value.get("contacts", [])}
            for message in value.get("messages", []):
                kind, text, payload_id = _normalize(message)
                sender = message.get("from", "")
                messages.append(
                    InboundMessage(
                        channel="whatsapp",
                        channel_account_external_id=phone_number_id,
                        channel_message_id=message.get("id", ""),
                        sender_id=sender,
                        sender_name=names.get(sender),
                        kind=kind,  # type: ignore[arg-type]
                        text=text,
                        payload_id=payload_id,
                        raw=message,
                    )
                )
            for status in value.get("statuses", []):
                statuses.append(
                    StatusUpdate(
                        phone_number_id=phone_number_id,
                        channel_message_id=status.get("id", ""),
                        status=status.get("status", ""),
                        recipient_id=status.get("recipient_id"),
                    )
                )
    return ParsedWebhook(messages, statuses)
