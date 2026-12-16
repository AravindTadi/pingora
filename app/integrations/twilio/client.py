"""Twilio Programmable Messaging client for sending WhatsApp messages.

Replies inside WhatsApp's 24-hour customer service window are free-form text (``Body``).
Outside it WhatsApp only accepts approved templates, which Twilio addresses by Content
SID (``ContentSid`` + ``ContentVariables``).

The adapter is text only: reply buttons are rendered as "Reply '...'" hints, because
interactive messages on Twilio need a Content template per message shape.

Every call names the sender it sends from. A sender on a restaurant's Twilio subaccount is
sent through that subaccount's URL with that subaccount's credentials; only a sender without
a subaccount (the Sandbox) uses the platform account. This module only sends messages:
creating subaccounts and registering senders lives in ``provisioning.py``.

API reference: https://www.twilio.com/docs/messaging/api/message-resource
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from app.channels.types import OutboundMessage, SenderAccount, SendResult
from app.config import Settings
from app.integrations.twilio.addresses import to_whatsapp_address
from app.integrations.twilio.credentials import CredentialsUnavailable, TwilioCredentialResolver
from app.logging_config import get_logger

log = get_logger(__name__)

# Twilio rejects a Body over 1,600 characters. Stay under it so characters that count
# double (emoji) cannot tip a chunk over the limit.
MAX_BODY = 1500
_CONTENT_SID = re.compile(r"HX[0-9a-fA-F]{32}")


def split_text(text: str, limit: int = MAX_BODY) -> list[str]:
    """Split ``text`` into chunks of at most ``limit`` characters.

    Breaks at a line break when there is one, otherwise at a space, so an order summary
    is never cut mid-line and its total is never dropped.
    """
    chunks: list[str] = []
    rest = text.strip()
    while len(rest) > limit:
        window = rest[: limit + 1]
        cut = window.rfind("\n")
        if cut <= 0:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        chunks.append(rest)
    return chunks


class TwilioWhatsAppClient:
    def __init__(
        self,
        settings: Settings,
        http: httpx.AsyncClient | None = None,
        credentials: TwilioCredentialResolver | None = None,
    ) -> None:
        self._settings = settings
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0))
        # Without a secret store the resolver still serves the platform account.
        self._credentials = credentials or TwilioCredentialResolver(settings)

    async def aclose(self) -> None:
        await self._http.aclose()

    @staticmethod
    def render_text(message: OutboundMessage) -> str:
        """The message as plain text, with reply buttons turned into typed-reply hints."""
        text = message.text
        if message.buttons:
            text += "\n\n" + " / ".join(f"Reply '{b.title}'" for b in message.buttons)
        return text

    async def _post(self, account: SenderAccount, data: dict[str, str]) -> SendResult:
        settings = self._settings
        if not settings.whatsapp_send_enabled:
            log.info("twilio.send_disabled", to=data.get("To"))
            return SendResult(channel_message_id=None, ok=True)
        try:
            credentials = await self._credentials.for_account(account)
        except CredentialsUnavailable as exc:
            log.warning("twilio.not_configured", provider_account_sid=account.provider_account_id, reason=str(exc))
            return SendResult(channel_message_id=None, ok=False, error=str(exc))
        if settings.twilio_status_callback_url:
            data = {**data, "StatusCallback": settings.twilio_status_callback_url}
        url = f"{settings.twilio_api_base_url}/2010-04-01/Accounts/{credentials.account_sid}/Messages.json"
        auth = httpx.BasicAuth(credentials.account_sid, credentials.auth_token)
        try:
            response = await self._http.post(url, data=data, auth=auth)
        except httpx.HTTPError as exc:
            # The outcome is unknown (the request may have reached Twilio), so it is
            # reported as failed and never retried here: a retry could send it twice.
            log.warning("twilio.send_failed", error=str(exc))
            return SendResult(channel_message_id=None, ok=False, error=str(exc))
        body = _json(response)
        if response.status_code >= 400:
            code = body.get("code")
            log.warning("twilio.send_rejected", status=response.status_code, code=code, message=body.get("message"))
            error = f"HTTP {response.status_code}" + (f" (Twilio error {code})" if code else "")
            return SendResult(channel_message_id=None, ok=False, error=error)
        # A SID means Twilio accepted the message, not that it was delivered; delivery
        # arrives later on the status callback.
        return SendResult(channel_message_id=body.get("sid"), ok=True)

    async def send(self, *, account: SenderAccount, recipient_id: str, message: OutboundMessage) -> SendResult:
        """Send free-form text. A long message goes out as several messages, in order; the
        result carries the last one's SID, or the first failure."""
        chunks = split_text(self.render_text(message))
        result = SendResult(channel_message_id=None, ok=False, error="Empty message")
        for chunk in chunks:
            result = await self._post(
                account,
                {
                    "From": to_whatsapp_address(account.external_id),
                    "To": to_whatsapp_address(recipient_id),
                    "Body": chunk,
                },
            )
            if not result.ok:
                break
        return result

    async def send_template(
        self, *, account: SenderAccount, recipient_id: str, template_name: str, language: str, params: list[str]
    ) -> SendResult:
        """Send an approved template, required outside the 24-hour customer service window.

        ``template_name`` is the template's Twilio Content SID (``HX...``). ``language``
        is unused: a Content template already carries its language. ``params`` fill the
        template variables ``{{1}}``, ``{{2}}``, ... in order.
        """
        if not _CONTENT_SID.fullmatch(template_name):
            log.warning("twilio.template_not_content_sid", template=template_name)
            return SendResult(channel_message_id=None, ok=False, error="Template is not a Twilio Content SID (HX...)")
        data = {
            "From": to_whatsapp_address(account.external_id),
            "To": to_whatsapp_address(recipient_id),
            "ContentSid": template_name,
        }
        if params:
            data["ContentVariables"] = json.dumps({str(i): value for i, value in enumerate(params, start=1)})
        return await self._post(account, data)

    async def mark_read(self, *, account: SenderAccount, channel_message_id: str) -> None:
        """Read receipts and typing indicators are not sent through Twilio; nothing to do."""
        return None


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}
