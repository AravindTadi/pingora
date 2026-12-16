"""Twilio account provisioning: subaccounts and WhatsApp senders.

Kept apart from ``client.py`` on purpose. That module sends messages for a sender that
already exists; this one creates the things a new restaurant needs, and is only used by
the onboarding service (``app/services/onboarding.py``).

* A subaccount is created with the platform (parent) account's credentials:
  ``POST /2010-04-01/Accounts.json``.
* A WhatsApp sender is registered inside a subaccount, with that subaccount's credentials:
  ``POST https://messaging.twilio.com/v2/Channels/Senders``. The WABA id comes from Meta
  Embedded Signup, which the restaurant completes in a browser.

References:
https://www.twilio.com/docs/iam/api/subaccounts
https://www.twilio.com/docs/whatsapp/isv/tech-provider-program/integration-guide
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import Settings
from app.integrations.twilio.addresses import to_whatsapp_address
from app.integrations.twilio.credentials import TwilioCredentials, platform_credentials
from app.logging_config import get_logger

log = get_logger(__name__)


class TwilioProvisioningError(Exception):
    """Twilio refused or could not be reached. Never carries credentials."""

    def __init__(self, message: str, *, status: int | None = None, code: int | str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Subaccount:
    sid: str
    auth_token: str = field(repr=False)
    friendly_name: str = ""
    status: str = ""

    @property
    def credentials(self) -> TwilioCredentials:
        return TwilioCredentials(self.sid, self.auth_token)


@dataclass(frozen=True)
class RegisteredSender:
    sid: str  # "XE..."
    status: str  # CREATING until WhatsApp brings the number online, then ONLINE


class TwilioProvisioningClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0))

    async def aclose(self) -> None:
        await self._http.aclose()

    async def create_subaccount(self, friendly_name: str) -> Subaccount:
        """Create a subaccount of the platform account. Its auth token is in the result and
        must go straight to the secret store."""
        parent = platform_credentials(self._settings)
        if parent is None:
            raise TwilioProvisioningError("The platform Twilio account is not configured")
        body = await self._request(
            f"{self._settings.twilio_api_base_url}/2010-04-01/Accounts.json",
            parent,
            data={"FriendlyName": friendly_name[:64]},
        )
        sid, auth_token = body.get("sid"), body.get("auth_token")
        if not isinstance(sid, str) or not isinstance(auth_token, str) or not sid or not auth_token:
            raise TwilioProvisioningError("Twilio returned a subaccount without a SID or auth token")
        return Subaccount(
            sid=sid,
            auth_token=auth_token,
            friendly_name=str(body.get("friendly_name") or ""),
            status=str(body.get("status") or ""),
        )

    async def register_whatsapp_sender(
        self,
        credentials: TwilioCredentials,
        *,
        phone_number: str,
        waba_id: str,
        display_name: str,
        callback_url: str,
        status_callback_url: str,
    ) -> RegisteredSender:
        """Register a WhatsApp sender in the subaccount ``credentials`` belong to, with its
        webhooks pointed at this application."""
        payload = {
            "sender_id": to_whatsapp_address(phone_number),
            "configuration": {"waba_id": waba_id},
            "profile": {"name": display_name},
            "webhook": {
                "callback_url": callback_url,
                "callback_method": "POST",
                "status_callback_url": status_callback_url,
                "status_callback_method": "POST",
            },
        }
        body = await self._request(
            f"{self._settings.twilio_messaging_api_base_url}/v2/Channels/Senders", credentials, json=payload
        )
        sid = body.get("sid")
        if not isinstance(sid, str) or not sid:
            raise TwilioProvisioningError("Twilio returned a sender without a SID")
        return RegisteredSender(sid=sid, status=str(body.get("status") or ""))

    async def _request(
        self,
        url: str,
        credentials: TwilioCredentials,
        *,
        data: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        auth = httpx.BasicAuth(credentials.account_sid, credentials.auth_token)
        try:
            response = await self._http.post(url, data=data, json=json, auth=auth)
        except httpx.HTTPError as exc:
            raise TwilioProvisioningError(f"Could not reach Twilio: {type(exc).__name__}") from exc
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if response.status_code >= 400:
            code = body.get("code")
            log.warning("twilio.provisioning_rejected", status=response.status_code, code=code)
            raise TwilioProvisioningError(
                f"Twilio answered HTTP {response.status_code}" + (f" (error {code})" if code else ""),
                status=response.status_code,
                code=code,
            )
        return body
