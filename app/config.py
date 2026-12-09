"""Application settings, loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    # MVP auth for the restaurant admin/staff API. Replace with Cognito JWTs later.
    admin_api_key: SecretStr = SecretStr("change-me")

    # --- AWS Bedrock (Claude) -------------------------------------------------
    aws_region: str = "us-east-1"
    aws_profile: str | None = None
    bedrock_model_id: str = "us.anthropic.claude-sonnet-5-5"  # US geo inference profile
    bedrock_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    bedrock_max_tokens: int = 8000
    bedrock_timeout_seconds: float = 60.0
    llm_provider: Literal["bedrock", "fake"] = "bedrock"

    # --- AI orchestration budgets --------------------------------------------
    ai_max_tool_iterations: int = 6
    ai_history_messages: int = 40

    # --- WhatsApp Business Cloud API -----------------------------------------
    whatsapp_api_base_url: str = "https://graph.facebook.com"
    whatsapp_api_version: str = "v27.0"
    whatsapp_access_token: SecretStr = SecretStr("")
    whatsapp_app_secret: SecretStr = SecretStr("")
    whatsapp_verify_token: SecretStr = SecretStr("")
    whatsapp_verify_signature: bool = True
    whatsapp_send_enabled: bool = True  # set false to log outbound messages instead of sending

    # --- Background work -----------------------------------------------------
    worker_concurrency: int = 4
    outbox_poll_interval_seconds: float = 2.0
    run_background_workers: bool = True

    # --- Ordering policy -----------------------------------------------------
    cart_ttl_hours: int = 3
    conversation_idle_hours: int = 24

    @model_validator(mode="after")
    def _defaults(self) -> Settings:
        if not self.database_admin_url:
            self.database_admin_url = self.database_url
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()


def sync_url(url: str) -> str:
    """Alembic runs migrations through the async engine too, but some tooling wants a plain URL."""
    return url.replace("+asyncpg", "")


__all__ = ["Settings", "get_settings", "sync_url"]
