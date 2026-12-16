"""WhatsApp Business Cloud API (Meta Graph API) client for sending messages.

Selected with WHATSAPP_PROVIDER=meta; the default provider is Twilio
(``app/integrations/twilio``)."""

from __future__ import annotations

from typing import Any

import httpx

from app.channels.types import OutboundMessage, SenderAccount, SendResult
from app.config import Settings
from app.logging_config import get_logger

log = get_logger(__name__)

MAX_TEXT = 4096
MAX_INTERACTIVE_BODY = 1024
MAX_BUTTON_TITLE = 20
MAX_BUTTONS = 3


class WhatsAppClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0))

    async def aclose(self) -> None:
        await self._http.aclose()

    def _url(self, phone_number_id: str) -> str:
        s = self._settings
        return f"{s.whatsapp_api_base_url}/{s.whatsapp_api_version}/{phone_number_id}/messages"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._settings.whatsapp_access_token.get_secret_value()}"}

    @staticmethod
    def build_payload(recipient_id: str, message: OutboundMessage) -> dict[str, Any]:
        """Plain text, or an interactive reply-button message when buttons are present."""
        if message.buttons and len(message.text) <= MAX_INTERACTIVE_BODY:
            return {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": recipient_id,
                "type": "interactive",
                "interactive": {
                    "type": "button",
                    "body": {"text": message.text},
                    "action": {
                        "buttons": [
                            {"type": "reply", "reply": {"id": b.id, "title": b.title[:MAX_BUTTON_TITLE]}}
                            for b in message.buttons[:MAX_BUTTONS]
                        ]
                    },
                },
            }
        text = message.text
        if message.buttons:  # body too long for interactive: fall back to text instructions
            text += "\n\n" + " / ".join(f"Reply '{b.title}'" for b in message.buttons)
        return {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": recipient_id,
            "type": "text",
            "text": {"preview_url": False, "body": text[:MAX_TEXT]},
        }

    @staticmethod
    def build_template_payload(
        recipient_id: str, template_name: str, language: str, body_params: list[str]
    ) -> dict[str, Any]:
        """Template messages are required outside the 24-hour customer service window."""
        return {
            "messaging_product": "whatsapp",
            "to": recipient_id,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language},
                "components": [{"type": "body", "parameters": [{"type": "text", "text": p} for p in body_params]}],
            },
        }

    async def _post(self, phone_number_id: str, payload: dict[str, Any]) -> SendResult:
        if not self._settings.whatsapp_send_enabled:
            log.info("whatsapp.send_disabled", to=payload.get("to"), payload_type=payload.get("type"))
            return SendResult(channel_message_id=None, ok=True)
        try:
            response = await self._http.post(self._url(phone_number_id), json=payload, headers=self._headers())
        except httpx.HTTPError as exc:
            log.warning("whatsapp.send_failed", error=str(exc))
            return SendResult(channel_message_id=None, ok=False, error=str(exc))
        if response.status_code >= 400:
            log.warning("whatsapp.send_rejected", status=response.status_code, body=response.text[:500])
            return SendResult(channel_message_id=None, ok=False, error=f"HTTP {response.status_code}")
        data = response.json()
        message_id = (data.get("messages") or [{}])[0].get("id")
        return SendResult(channel_message_id=message_id, ok=True)

    async def send(self, *, account: SenderAccount, recipient_id: str, message: OutboundMessage) -> SendResult:
        return await self._post(account.external_id, self.build_payload(recipient_id, message))

    async def send_template(
        self, *, account: SenderAccount, recipient_id: str, template_name: str, language: str, params: list[str]
    ) -> SendResult:
        payload = self.build_template_payload(recipient_id, template_name, language, params)
        return await self._post(account.external_id, payload)

    async def mark_read(self, *, account: SenderAccount, channel_message_id: str) -> None:
        """Mark the customer's message read and show a typing indicator while the AI works."""
        payload = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": channel_message_id,
            "typing_indicator": {"type": "text"},
        }
        result = await self._post(account.external_id, payload)
        if not result.ok:
            log.debug("whatsapp.mark_read_failed", error=result.error)
