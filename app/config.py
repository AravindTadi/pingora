"""Application settings, loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_TWILIO_ACCOUNT_SID = re.compile(r"AC[0-9a-fA-F]{32}")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- App -----------------------------------------------------------------
    app_name: str = "restaurant-ordering"
    environment: Literal["local", "test", "staging", "production"] = "local"
    log_level: str = "INFO"
    log_json: bool = False

    # --- Database ------------------------------------------------------------
    # The app connects as a role WITHOUT BYPASSRLS so Postgres row-level security
    # is enforced. Migrations and the seed script use the privileged owner role.
    database_url: str = "postgresql+asyncpg://restaurant_app:app_password@localhost:5432/restaurant"
    database_admin_url: str | None = None  # defaults to database_url when unset
    database_app_role: str = "restaurant_app"  # granted table privileges by migrations
    database_echo: bool = False
    database_pool_size: int = 10

    # --- Admin API -----------------------------------------------------------
    # The platform operator's key (X-Admin-Api-Key): every tenant, plus tenant creation
    # and WhatsApp onboarding. Restaurants use their own per-tenant API keys with a role
    # (Authorization: Bearer ...), created through /v1/tenants/{tenant_id}/api-keys.
    admin_api_key: SecretStr = SecretStr("change-me")

    # --- Secret store (per-restaurant provider credentials) --------------------
    # channel_account.credentials_secret_arn holds an AWS Secrets Manager ARN. Outside
    # production it may also be "env:NAME", read from the environment variable NAME, so a
    # subaccount can be tried locally without AWS. Credentials never live in the database.
    secrets_name_prefix: str = "pingora"  # new secrets are named <prefix>/tenants/<id>/twilio
    credentials_cache_seconds: float = 300.0

    # --- AWS Bedrock (Amazon Nova via Converse, or Claude via the Messages API) ---
    aws_region: str = "us-east-1"
    aws_profile: str | None = None
    bedrock_model_id: str = "amazon.nova-micro-v1:0"  # any "amazon.nova" ID uses Converse
    bedrock_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"  # Claude 5.x only
    bedrock_max_tokens: int = 8000  # capped at 5000 for Nova
    bedrock_timeout_seconds: float = 60.0
    llm_provider: Literal["bedrock", "fake"] = "bedrock"

    # --- AI orchestration budgets --------------------------------------------
    ai_max_tool_iterations: int = 6
    ai_history_messages: int = 40

    # --- Safety --------------------------------------------------------------
    # Mask emails, phone numbers and card numbers in customer text before it reaches the
    # model, the stored transcript and the logs.
    pii_masking_enabled: bool = True
    # Keep the provider's raw webhook payload on each inbound message (holds the sender's
    # phone number and profile name). Off by default; turn on only to debug an adapter.
    store_raw_webhook_payloads: bool = False
    # Amazon Bedrock Guardrails id for sexual/hate content moderation (ApplyGuardrail API).
    # Empty = no guardrail call. Version is a number or "DRAFT".
    bedrock_guardrail_id: str = ""
    bedrock_guardrail_version: str = "DRAFT"
    # Extra whole-word terms that block a message, as a JSON list: ["term one","term two"].
    moderation_blocked_terms: list[str] = []

    # --- WhatsApp provider selection -----------------------------------------
    # "twilio" (default) uses Twilio Programmable Messaging: the Sandbox for development,
    # a registered WhatsApp sender in production. "meta" calls the WhatsApp Business
    # Cloud API directly. Only the selected provider's webhook routes are served.
    whatsapp_provider: Literal["twilio", "meta"] = "twilio"
    whatsapp_send_enabled: bool = True  # set false to log outbound messages instead of sending

    # --- Twilio Programmable Messaging ---------------------------------------
    # The account below is Pingora's own (parent) Twilio account. It serves the Sandbox
    # and every channel account without a subaccount, and it creates the subaccounts.
    # A restaurant's subaccount credentials are never set here: see the secret store.
    twilio_api_base_url: str = "https://api.twilio.com"
    twilio_messaging_api_base_url: str = "https://messaging.twilio.com"  # WhatsApp Senders API
    twilio_account_sid: str = ""  # "AC" + 32 hex characters, from the Twilio Console
    twilio_auth_token: SecretStr = SecretStr("")
    twilio_verify_signature: bool = True  # never turn off outside local experiments
    # The exact public URLs configured in Twilio, query string included. Twilio signs
    # each request with the URL it called, so behind a tunnel or proxy these must be set;
    # when empty the URL of the request as the app sees it is used.
    #   inbound messages : https://<host>/v1/webhooks/twilio/whatsapp
    #   delivery reports : https://<host>/v1/webhooks/twilio/status
    # The status URL is also sent as StatusCallback with every outbound message.
    twilio_webhook_url: str = ""
    twilio_status_callback_url: str = ""
    # Connectivity test only: when set, an inbound message is answered at once with this
    # text as TwiML and is not stored or passed to the assistant. Leave empty to take orders.
    twilio_connectivity_test_reply: str = ""

    # --- WhatsApp Business Cloud API (Meta), used when whatsapp_provider = "meta" ---
    whatsapp_api_base_url: str = "https://graph.facebook.com"
    whatsapp_api_version: str = "v27.0"
    whatsapp_access_token: SecretStr = SecretStr("")
    whatsapp_app_secret: SecretStr = SecretStr("")
    whatsapp_verify_token: SecretStr = SecretStr("")
    whatsapp_verify_signature: bool = True

    # --- Clover POS (Platform REST API v3 + OAuth v2) -------------------------
    # Off by default. Each step has its own switch so a merchant can be brought up in
    # stages: read the menu, then create orders, then print. See docs/clover-integration.md.
    clover_enabled: bool = False
    clover_env: Literal["sandbox", "production"] = "sandbox"
    # Leave empty to use Clover's hosts for clover_env. A value is accepted only when it is
    # exactly one of those hosts, so a sandbox app can never be pointed at production.
    clover_api_base_url: str = ""
    clover_authorize_base_url: str = ""
    clover_client_id: str = ""  # the Clover app ID
    clover_client_secret: SecretStr = SecretStr("")
    # The exact callback registered for the app: https://<host>/v1/integrations/clover/oauth/callback
    clover_redirect_uri: str = ""
    # Where the browser lands after the callback (a dashboard page). The outcome is added
    # as ?clover=connected or ?clover=error&reason=<code>. Empty = a plain text answer.
    clover_admin_return_url: str = ""
    # The "Clover Auth Code" from the app's Webhooks settings, sent as X-Clover-Auth.
    clover_webhook_auth_code: SecretStr = SecretStr("")
    # Only while verifying the webhook URL in the Clover dashboard: accept the
    # {"verificationCode": ...} request and show the code to the platform operator.
    clover_webhook_setup_mode: bool = False
    clover_user_agent: str = "Pingora/1.0"
    clover_http_timeout_ms: int = 10000
    clover_token_refresh_skew_seconds: int = 300
    clover_oauth_attempt_ttl_minutes: int = 10
    clover_quote_enabled: bool = False  # take tax and total from Clover's atomic checkout
    clover_create_orders_enabled: bool = False
    clover_print_enabled: bool = False
    clover_menu_sync_interval_minutes: int = 30
    clover_worker_poll_seconds: float = 2.0
    # Sandbox only: a merchant-specific test token for first smoke tests without OAuth.
    clover_sandbox_test_merchant_id: str = ""
    clover_sandbox_test_access_token: SecretStr = SecretStr("")

    # --- Background work -----------------------------------------------------
    worker_concurrency: int = 4
    outbox_poll_interval_seconds: float = 2.0
    run_background_workers: bool = True

    # --- Ordering policy -----------------------------------------------------
    cart_ttl_hours: int = 3
    conversation_idle_hours: int = 24
    # How long a shown order summary can still be confirmed before it must be shown again.
    order_confirmation_ttl_minutes: int = 15

    @model_validator(mode="after")
    def _defaults(self) -> Settings:
        if not self.database_admin_url:
            self.database_admin_url = self.database_url
        if self.is_production and self.whatsapp_provider == "twilio":
            if not self.twilio_credentials_configured:
                raise ValueError("TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN must be set in production")
            if not self.twilio_verify_signature:
                raise ValueError("TWILIO_VERIFY_SIGNATURE must be true in production")
            if self.twilio_connectivity_test_reply:
                raise ValueError("TWILIO_CONNECTIVITY_TEST_REPLY must be empty in production")
        if self.clover_enabled:
            # Imported late: the Clover config module imports this one.
            from app.integrations.pos.clover.config import CloverConfig

            CloverConfig.from_settings(self)  # raises ValueError on a host/environment mismatch
            if self.is_production and self.clover_webhook_setup_mode:
                raise ValueError("CLOVER_WEBHOOK_SETUP_MODE must be false in production")
            if self.clover_env == "production" and not self.is_production:
                # A development or test deployment never talks to live merchants.
                raise ValueError("CLOVER_ENV=production is only accepted when ENVIRONMENT=production")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def twilio_credentials_configured(self) -> bool:
        """True once real Twilio credentials replace the placeholders."""
        return bool(_TWILIO_ACCOUNT_SID.fullmatch(self.twilio_account_sid)) and bool(
            self.twilio_auth_token.get_secret_value()
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()


def sync_url(url: str) -> str:
    """Alembic runs migrations through the async engine too, but some tooling wants a plain URL."""
    return url.replace("+asyncpg", "")


__all__ = ["Settings", "get_settings", "sync_url"]
