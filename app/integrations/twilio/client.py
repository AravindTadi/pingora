"""Twilio Programmable Messaging client for WhatsApp.

The Twilio adapter is intentionally plain-text only: Twilio Sandbox doesn't support
interactive reply buttons, and we don't need them for dev. Button fallbacks are
appended to the message body the same way the Meta client handles over-length bodies.
"""

from __future__ import annotations

import base64
import json

import httpx

from app.channels.types import OutboundMessage, SendResult
from app.config import Settings
from app.logging_config import get_logger

log = get_logger(__name__)

MAX_TEXT = 1600  # Twilio hard limit per message
WHATSAPP_PREFIX = "whatsapp:"


def _wa(number: str) -> str:
    """Normalize a bare E.164 (with or without '+') to Twilio's 'whatsapp:+...' form."""
    n = number.strip()
    if n.startswith(WHATSAPP_PREFIX):
        return n
    if not n.startswith("+"):
        n = "+" + n
    return WHATSAPP_PREFIX + n


class TwilioWhatsAppClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0))

    async def aclose(self) -> None:
        await self._http.aclose()

    def _url(self) -> str:
        account_sid = self._settings.twilio_account_sid
        return f"{self._settings.twilio_api_base_url}/2010-04-01/Accounts/{account_sid}/Messages.json"

    def _auth(self) -> httpx.BasicAuth:
        return httpx.BasicAuth(
            self._settings.twilio_account_sid,
            self._settings.twilio_auth_token.get_secret_value(),
        )

    @staticmethod
    def _flatten(message: OutboundMessage) -> str:
        """Collapse button hints into plain text (sandbox has no interactive messages)."""
        text = message.text
        if message.buttons:
            text += "\n\n" + " / ".join(f"Reply '{b.title}'" for b in message.buttons)
        return text[:MAX_TEXT]

    async def _post(self, data: dict[str, str]) -> SendResult:
        if not self._settings.whatsapp_send_enabled:
            log.info("twilio.send_disabled", to=data.get("To"))
            return SendResult(channel_message_id=None, ok=True)
        try:
            response = await self._http.post(self._url(), data=data, auth=self._auth())
        except httpx.HTTPError as exc:
            log.warning("twilio.send_failed", error=str(exc))
            return SendResult(channel_message_id=None, ok=False, error=str(exc))
        if response.status_code >= 400:
            log.warning("twilio.send_rejected", status=response.status_code, body=response.text[:500])
            return SendResult(channel_message_id=None, ok=False, error=f"HTTP {response.status_code}")
        body = response.json()
        return SendResult(channel_message_id=body.get("sid"), ok=True)

    async def send(self, *, account_external_id: str, recipient_id: str, message: OutboundMessage) -> SendResult:
        text = self._flatten(message)
        data: dict[str, str] = {"From": _wa(account_external_id), "To": _wa(recipient_id)}
        content_sid = self._settings.twilio_content_sid
        if content_sid:
            # WhatsApp caps a single template variable at 1024 chars.
            data["ContentSid"] = content_sid
            data["ContentVariables"] = json.dumps({"1": text[:1024]})
        else:
            data["Body"] = text
        return await self._post(data)

    async def send_template(
        self, *, account_external_id: str, recipient_id: str, template_name: str, language: str, params: list[str]
    ) -> SendResult:
        """Twilio Sandbox doesn't gate on templates, so fall back to plain text.

        For production we'd look up a Content SID (HX...) mapped to template_name and
        post ContentSid + ContentVariables; sandbox dev doesn't need that."""
        text = f"[{template_name}] " + " ".join(params) if params else f"[{template_name}]"
        return await self.send(
            account_external_id=account_external_id,
            recipient_id=recipient_id,
            message=OutboundMessage(text=text),
        )

    async def mark_read(self, *, account_external_id: str, channel_message_id: str) -> None:
        """Twilio has no read-receipt / typing-indicator API; no-op."""
        return None


def verify_signature(auth_token: str, url: str, params: dict[str, str], header_value: str | None) -> bool:
    """Validate X-Twilio-Signature.

    Twilio computes HMAC-SHA1 over (full request URL + concat of sorted key+value pairs
    of the POST params) with the account auth token, then base64 encodes it.
    """
    if not header_value or not auth_token:
        return False
    import hashlib
    import hmac

    data = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(auth_token.encode(), data.encode(), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode()
    return hmac.compare_digest(expected, header_value)
