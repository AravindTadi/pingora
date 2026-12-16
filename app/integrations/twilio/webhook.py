"""Twilio WhatsApp webhooks: signature validation, form parsing and TwiML replies.

Twilio POSTs ``application/x-www-form-urlencoded`` requests (not JSON) and expects TwiML
back. Inbound messages and delivery reports (status callbacks) have different fields; the
parser tells them apart and returns the same ``ParsedWebhook`` the Meta adapter does.

Field reference: https://www.twilio.com/docs/messaging/guides/webhook-request
"""

from __future__ import annotations

from collections.abc import Mapping

from twilio.request_validator import RequestValidator
from twilio.twiml.messaging_response import MessagingResponse

from app.channels.types import InboundKind, InboundMessage, ParsedWebhook, StatusUpdate
from app.integrations.twilio.addresses import whatsapp_digits

SIGNATURE_HEADER = "X-Twilio-Signature"
TWIML_MEDIA_TYPE = "text/xml"
# The message is handled in the background and answered through the REST API, so the
# webhook itself tells Twilio to send nothing.
EMPTY_TWIML = str(MessagingResponse())

# An inbound message reports itself as "received"; every other status is a delivery
# report for a message we sent.
_INBOUND_STATUSES = frozenset({"received", "receiving"})


class TwilioPayloadError(ValueError):
    """A signed request without the fields every Twilio messaging webhook carries."""


def verify_signature(auth_token: str, url: str, params: Mapping[str, str], header_value: str | None) -> bool:
    """Validate ``X-Twilio-Signature`` with Twilio's own validator.

    ``url`` must be the exact public URL configured in Twilio, query string included.
    ``params`` are the POST fields; pass a multi-dict (``getlist``) so repeated field
    names are signed the way Twilio signs them.
    """
    if not auth_token or not url or not header_value:
        return False
    return bool(RequestValidator(auth_token).validate(url, params, header_value))


def _delivery_status(form: Mapping[str, str]) -> str | None:
    """The status of a delivery report, or None when the request is an inbound message."""
    status = (form.get("MessageStatus") or form.get("SmsStatus") or "").lower()
    return status if status and status not in _INBOUND_STATUSES else None


def business_number(form: Mapping[str, str]) -> str | None:
    """The digits of our own sender in this request: ``To`` on an inbound message, ``From``
    on a delivery report. None when that address is not a WhatsApp phone number.

    Read before the signature is checked, to choose whose credentials must have signed the
    request. It decides nothing by itself: a request is only accepted once that signature
    is valid.
    """
    address = form.get("From") if _delivery_status(form) else form.get("To")
    return whatsapp_digits(address or "")


def message_twiml(text: str) -> str:
    """TwiML that replies with one message, for the connectivity test."""
    response = MessagingResponse()
    response.message(text)
    return str(response)


def _kind_and_text(form: Mapping[str, str]) -> tuple[InboundKind, str, str | None]:
    """Return (kind, text, payload_id), in the same normalized shape as the Meta adapter."""
    body = (form.get("Body") or "").strip()
    payload = form.get("ButtonPayload")
    if payload:  # a tap on a quick-reply button
        title = form.get("ButtonText") or body
        return "button", f"[button:{payload}] {title}".strip(), payload
    try:
        num_media = int(form.get("NumMedia") or 0)
    except ValueError:
        num_media = 0
    if num_media > 0:
        # Media is never downloaded here; the assistant only learns that something was sent.
        media_type = form.get("MediaContentType0") or ""
        if media_type.startswith("image/"):
            return "image", f"[image] {body}".strip(), None
        if media_type.startswith("audio/"):
            return "audio", "[voice note]", None
        return "unsupported", f"[unsupported media: {media_type or 'unknown'}]", None
    if form.get("Latitude") and form.get("Longitude"):
        label = form.get("Label") or form.get("Address") or ""
        return "location", f"[location] {label}".strip(), None
    if not body:
        return "unsupported", "[unsupported message]", None
    return "text", body, None


def parse_form(form: Mapping[str, str]) -> ParsedWebhook:
    """Parse one Twilio request into at most one inbound message or one status update.

    Raises ``TwilioPayloadError`` when required fields are missing. Returns an empty
    result when an address is not a WhatsApp phone number, which this adapter cannot
    route yet.
    """
    message_sid = form.get("MessageSid") or form.get("SmsMessageSid") or form.get("SmsSid") or ""
    from_address = form.get("From") or ""
    to_address = form.get("To") or ""
    if not message_sid or not from_address:
        raise TwilioPayloadError("MessageSid and From are required")

    status = _delivery_status(form)
    if status:
        # Delivery report: "From" is our sender, "To" (when present) the customer.
        sender = whatsapp_digits(from_address)
        if sender is None:
            return ParsedWebhook()
        update = StatusUpdate(
            channel_account_external_id=sender,
            channel_message_id=message_sid,
            status=status,
            recipient_id=whatsapp_digits(to_address),
            error_code=form.get("ErrorCode") or None,
        )
        return ParsedWebhook(statuses=[update])

    if not to_address:
        raise TwilioPayloadError("To is required on an inbound message")
    customer = whatsapp_digits(from_address)
    sender = whatsapp_digits(to_address)
    if customer is None or sender is None:
        return ParsedWebhook()
    kind, text, payload_id = _kind_and_text(form)
    message = InboundMessage(
        channel="whatsapp",
        channel_account_external_id=sender,
        channel_message_id=message_sid,
        sender_id=customer,
        sender_name=form.get("ProfileName") or None,
        kind=kind,
        text=text,
        payload_id=payload_id,
        raw=dict(form),
    )
    return ParsedWebhook(messages=[message])
