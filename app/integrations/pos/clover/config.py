"""Clover environment configuration.

The hosts are fixed per environment (https://docs.clover.com/dev/docs/use-oauth and
https://docs.clover.com/dev/docs/making-rest-api-calls). They are never taken from a
merchant, a webhook or a response, and an override is accepted only when it names the
environment's own host, so sandbox credentials cannot be sent to production or the reverse.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlsplit

if TYPE_CHECKING:
    from app.config import Settings

# environment -> (REST and token host, browser authorization host). North America.
HOSTS: dict[str, tuple[str, str]] = {
    "sandbox": ("https://apisandbox.dev.clover.com", "https://sandbox.dev.clover.com"),
    "production": ("https://api.clover.com", "https://www.clover.com"),
}
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
CALLBACK_SUFFIX = "/v1/integrations/clover/oauth/callback"


def _resolve(override: str, expected: str, name: str, env: str) -> str:
    value = override.strip().rstrip("/")
    if value and value != expected:
        raise ValueError(f"{name} must be {expected} when CLOVER_ENV={env} (or be left empty)")
    return expected


@dataclass(frozen=True)
class CloverConfig:
    env: str
    api_base_url: str
    authorize_base_url: str
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    webhook_auth_code: str = field(repr=False)
    user_agent: str
    timeout_seconds: float
    refresh_skew_seconds: int

    @classmethod
    def from_settings(cls, settings: Settings) -> CloverConfig:
        env = settings.clover_env
        if env not in HOSTS:
            raise ValueError(f"CLOVER_ENV must be one of {sorted(HOSTS)}")
        api, authorize = HOSTS[env]
        api = _resolve(settings.clover_api_base_url, api, "CLOVER_API_BASE_URL", env)
        authorize = _resolve(settings.clover_authorize_base_url, authorize, "CLOVER_AUTHORIZE_BASE_URL", env)
        redirect_uri = settings.clover_redirect_uri.strip()
        if redirect_uri:
            parts = urlsplit(redirect_uri)
            local = parts.hostname in _LOCAL_HOSTS
            if parts.scheme != "https" and not (parts.scheme == "http" and local and env == "sandbox"):
                raise ValueError("CLOVER_REDIRECT_URI must be an https URL")
            if not parts.path.endswith(CALLBACK_SUFFIX) or parts.query or parts.fragment:
                raise ValueError(f"CLOVER_REDIRECT_URI must end with {CALLBACK_SUFFIX}")
        if env == "production" and settings.clover_sandbox_test_access_token.get_secret_value():
            raise ValueError("CLOVER_SANDBOX_TEST_ACCESS_TOKEN must be empty when CLOVER_ENV=production")
        if not settings.clover_user_agent.strip():
            raise ValueError("CLOVER_USER_AGENT must not be empty: Clover requires the header")
        return cls(
            env=env,
            api_base_url=api,
            authorize_base_url=authorize,
            client_id=settings.clover_client_id.strip(),
            client_secret=settings.clover_client_secret.get_secret_value(),
            redirect_uri=redirect_uri,
            webhook_auth_code=settings.clover_webhook_auth_code.get_secret_value(),
            user_agent=settings.clover_user_agent.strip(),
            timeout_seconds=settings.clover_http_timeout_ms / 1000,
            refresh_skew_seconds=settings.clover_token_refresh_skew_seconds,
        )

    @property
    def oauth_configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)

    def start_url(self, attempt_token: str) -> str:
        """The first stop of a connect attempt: our own page that binds the attempt to the
        browser (a cookie) and then sends it on to Clover."""
        base = self.redirect_uri.removesuffix("/callback")
        return f"{base}/start?{urlencode({'attempt': attempt_token})}"

    @property
    def cookie_path(self) -> str:
        return urlsplit(self.redirect_uri).path.removesuffix("/oauth/callback") or "/"

    @property
    def cookie_secure(self) -> bool:
        return not self.redirect_uri.startswith("http://")

    def authorize_url(self, state: str) -> str:
        """Where the merchant's browser is sent to approve the app.

        Clover documents ``client_id`` and ``redirect_uri``. ``state`` is sent as well: it is
        harmless if Clover drops it, and checked on the way back if Clover echoes it.
        """
        query = urlencode({"client_id": self.client_id, "redirect_uri": self.redirect_uri, "state": state})
        return f"{self.authorize_base_url}/oauth/v2/authorize?{query}"
