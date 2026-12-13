"""Parsing of Twilio WhatsApp webhooks (form-encoded, not JSON)."""

from __future__ import annotations

from app.channels.types import InboundMessage
from app.integrations.twilio.client import WHATSAPP_PREFIX, verify_signature
from app.integrations.whatsapp.webhook import ParsedWebhook, StatusUpdate

__all__ = ["ParsedWebhook", "StatusUpdate", "parse_form", "verify_signature"]


def _strip(number: str) -> str:
    """Turn 'whatsapp:+14155238886' into '14155238886' — what we store as external_id / wa_id."""
    n = number.removeprefix(WHATSAPP_PREFIX)
    return n.lstrip("+")


def _kind_and_text(form: dict[str, str]) -> tuple[str, str]:
    num_media = int(form.get("NumMedia") or "0")
    body = form.get("Body", "") or ""
    if num_media > 0:
        media_type = form.get("MediaContentType0", "")
        if media_type.startswith("image/"):
            return "image", f"[image] {body}".strip()
        if media_type.startswith("audio/"):
            return "audio", "[voice note]"
        return "unsupported", f"[unsupported media: {media_type}]"
    if form.get("Latitude") and form.get("Longitude"):
        label = form.get("Label") or form.get("Address") or ""
        return "location", f"[location] {label}".strip()
    return "text", body


def parse_form(form: dict[str, str]) -> ParsedWebhook:
    """Twilio sends either an inbound message (has 'Body' / 'NumMedia') or a status callback
    (has 'MessageStatus'). The shape of each form differs; we route on the fields present."""
    messages: list[InboundMessage] = []
    statuses: list[StatusUpdate] = []
    message_sid = form.get("MessageSid") or form.get("SmsMessageSid") or ""
    from_number = form.get("From", "")
    to_number = form.get("To", "")

    # Status callback: no Body, has MessageStatus.
    status = form.get("MessageStatus") or form.get("SmsStatus")
    if status and "Body" not in form and "NumMedia" not in form:
        statuses.append(
            StatusUpdate(
                phone_number_id=_strip(from_number),  # Twilio status callbacks put our number in 'From'
                channel_message_id=message_sid,
                status=status,
                recipient_id=_strip(to_number) if to_number else None,
            )
        )
        return ParsedWebhook(messages, statuses)

    # Inbound message.
    if from_number and to_number:
        kind, text = _kind_and_text(form)
        messages.append(
            InboundMessage(
                channel="whatsapp",
                channel_account_external_id=_strip(to_number),
                channel_message_id=message_sid,
                sender_id=_strip(from_number),
                sender_name=form.get("ProfileName"),
                kind=kind,  # type: ignore[arg-type]
                text=text,
                payload_id=None,
                raw=dict(form),
            )
        )
    return ParsedWebhook(messages, statuses)
