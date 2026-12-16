"""Which Twilio credentials belong to which sender.

Every Twilio account has its own Account SID and Auth Token. The Auth Token signs that
account's webhooks and authenticates its REST calls, so a restaurant on its own subaccount
needs its own pair. This module resolves the pair for a sender:

* a sender on a subaccount: from the secret store, through ``credentials_ref``;
* a sender without one (the Twilio Sandbox, and every row from before subaccounts):
  the platform's own account from ``TWILIO_ACCOUNT_SID`` / ``TWILIO_AUTH_TOKEN``.

A subaccount never falls back to the platform credentials.

Secret format (JSON): ``{"account_sid": "AC...", "auth_token": "..."}``
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from app.channels.types import SenderAccount
from app.config import Settings
from app.integrations.secrets import SecretStore, SecretStoreError
from app.logging_config import get_logger

log = get_logger(__name__)

ACCOUNT_SID = re.compile(r"AC[0-9a-fA-F]{32}")
# A failed signature check may ask for a fresh read (the token was rotated), but not more
# often than this, so forged requests cannot turn into a stream of secret store calls.
MIN_REFRESH_SECONDS = 30.0


@dataclass(frozen=True)
class TwilioCredentials:
    account_sid: str
    auth_token: str = field(repr=False)


class CredentialsUnavailable(Exception):
    """No usable credentials for this sender. The message is safe to log and to return."""


def platform_credentials(settings: Settings) -> TwilioCredentials | None:
    """The platform's own Twilio account, or None until real values replace the placeholders."""
    if not settings.twilio_credentials_configured:
        return None
    return TwilioCredentials(settings.twilio_account_sid, settings.twilio_auth_token.get_secret_value())


class TwilioCredentialResolver:
    def __init__(
        self,
        settings: Settings,
        secrets: SecretStore | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._secrets = secrets
        self._clock = clock
        self._cache: dict[str, tuple[TwilioCredentials, float]] = {}

    async def for_account(self, account: SenderAccount, *, refresh: bool = False) -> TwilioCredentials:
        """Credentials for ``account``. Raises ``CredentialsUnavailable``.

        ``refresh`` re-reads a cached secret that is older than ``MIN_REFRESH_SECONDS``.
        """
        if account.provider_account_id is None:
            credentials = platform_credentials(self._settings)
            if credentials is None:
                raise CredentialsUnavailable("Twilio credentials are not configured")
            return credentials

        ref = account.credentials_ref
        if not ref:
            raise CredentialsUnavailable("The Twilio subaccount has no stored credentials")
        now = self._clock()
        cached = self._cache.get(ref)
        if cached is not None:
            age = now - cached[1]
            fresh_enough = age < MIN_REFRESH_SECONDS if refresh else age < self._settings.credentials_cache_seconds
            if fresh_enough:
                return self._checked(cached[0], account)

        credentials = await self._read(ref)
        self._cache[ref] = (credentials, now)
        return self._checked(credentials, account)

    def forget(self, ref: str) -> None:
        self._cache.pop(ref, None)

    async def _read(self, ref: str) -> TwilioCredentials:
        if self._secrets is None:
            raise CredentialsUnavailable("No secret store is configured")
        try:
            secret = await self._secrets.get(ref)
        except SecretStoreError as exc:
            raise CredentialsUnavailable(str(exc)) from exc
        account_sid, auth_token = secret.get("account_sid"), secret.get("auth_token")
        if not isinstance(account_sid, str) or not ACCOUNT_SID.fullmatch(account_sid):
            raise CredentialsUnavailable("The stored credentials have no valid account_sid")
        if not isinstance(auth_token, str) or not auth_token:
            raise CredentialsUnavailable("The stored credentials have no auth_token")
        return TwilioCredentials(account_sid, auth_token)

    @staticmethod
    def _checked(credentials: TwilioCredentials, account: SenderAccount) -> TwilioCredentials:
        # The secret must be for the subaccount the sender is mapped to. A mismatch means the
        # mapping or the secret is wrong; using it would act as a different Twilio account.
        if credentials.account_sid != account.provider_account_id:
            log.error("twilio.credentials_account_mismatch", provider_account_sid=account.provider_account_id)
            raise CredentialsUnavailable("The stored credentials belong to a different Twilio account")
        return credentials
