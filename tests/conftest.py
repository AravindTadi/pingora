"""Test fixtures.

Tests run against a real PostgreSQL database (row-level security, JSONB, advisory locks
are part of what we test). Configure with:

    TEST_DATABASE_ADMIN_URL  privileged role used to create the test DB, migrate and seed
    TEST_DATABASE_URL        the runtime app role (no BYPASSRLS), used by the code under test

Defaults match docker-compose: `docker compose up -d db` then `pytest`.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
ADMIN_URL = os.getenv(
    "TEST_DATABASE_ADMIN_URL", "postgresql+asyncpg://restaurant_owner:owner_password@localhost:5432/restaurant_test"
)
APP_URL = os.getenv(
    "TEST_DATABASE_URL", "postgresql+asyncpg://restaurant_app:app_password@localhost:5432/restaurant_test"
)

os.environ.update(
    {
        "ENVIRONMENT": "test",
        "DATABASE_URL": APP_URL,
        "DATABASE_ADMIN_URL": ADMIN_URL,
        "ADMIN_API_KEY": "test-admin-key",
        # Every provider setting is pinned here so a developer's .env cannot change a test.
        "WHATSAPP_PROVIDER": "twilio",
        "WHATSAPP_SEND_ENABLED": "false",
        "TWILIO_ACCOUNT_SID": "AC" + "0123456789abcdef" * 2,
        "TWILIO_AUTH_TOKEN": "test-twilio-auth-token",
        "TWILIO_VERIFY_SIGNATURE": "true",
        "TWILIO_WEBHOOK_URL": "https://pingora.test/v1/webhooks/twilio/whatsapp",
        "TWILIO_STATUS_CALLBACK_URL": "https://pingora.test/v1/webhooks/twilio/status",
        "TWILIO_CONNECTIVITY_TEST_REPLY": "",
        "WHATSAPP_APP_SECRET": "test-app-secret",
        "WHATSAPP_VERIFY_TOKEN": "test-verify-token",
        "WHATSAPP_VERIFY_SIGNATURE": "true",
        # Clover stays off by default, as in production; its tests switch it on per app.
        "CLOVER_ENABLED": "false",
        "CLOVER_ENV": "sandbox",
        "CLOVER_API_BASE_URL": "",
        "CLOVER_AUTHORIZE_BASE_URL": "",
        "CLOVER_CLIENT_ID": "",
        "CLOVER_CLIENT_SECRET": "",
        "CLOVER_REDIRECT_URI": "",
        "CLOVER_ADMIN_RETURN_URL": "",
        "CLOVER_WEBHOOK_AUTH_CODE": "",
        "CLOVER_WEBHOOK_SETUP_MODE": "false",
        "CLOVER_QUOTE_ENABLED": "false",
        "CLOVER_CREATE_ORDERS_ENABLED": "false",
        "CLOVER_PRINT_ENABLED": "false",
        "CLOVER_SANDBOX_TEST_MERCHANT_ID": "",
        "CLOVER_SANDBOX_TEST_ACCESS_TOKEN": "",
        "LLM_PROVIDER": "fake",
        "RUN_BACKGROUND_WORKERS": "false",
        # The sample restaurant listens on the Twilio Sandbox number.
        "SEED_TWILIO_WHATSAPP_NUMBER": "whatsapp:+14155238886",
    }
)

import httpx  # noqa: E402

from app.ai.fake_llm import ScriptedLLM  # noqa: E402
from app.channels.types import OutboundMessage, SenderAccount, SendResult  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import session as db  # noqa: E402
from app.integrations.secrets import SecretStoreError  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Conversation, Customer, Restaurant  # noqa: E402
from app.services import catalog, conversations  # noqa: E402

CHICAGO = ZoneInfo("America/Chicago")
# A Wednesday evening, well inside opening hours (11:00-22:00).
OPEN_NOW = datetime(2026, 12, 9, 18, 0, tzinfo=CHICAGO)


async def _recreate_database() -> None:
    url = make_url(ADMIN_URL)
    maintenance = create_async_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    async with maintenance.connect() as conn:
        await conn.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :d AND pid <> pg_backend_pid()"
            ),
            {"d": url.database},
        )
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}"'))
        await conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    await maintenance.dispose()


@pytest.fixture(scope="session", autouse=True)
def database() -> None:
    asyncio.run(_recreate_database())
    env = {**os.environ}
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=env, check=True)
    subprocess.run([sys.executable, "-m", "scripts.seed"], cwd=ROOT, env=env, check=True, capture_output=True)


@pytest_asyncio.fixture(scope="session")
async def engine_ready(database: None) -> AsyncIterator[None]:
    get_settings.cache_clear()
    db.init_engine(get_settings())
    yield
    await db.dispose_engine()


@pytest_asyncio.fixture
async def session(engine_ready: None) -> AsyncIterator[AsyncSession]:
    async with db.get_sessionmaker()() as s:
        yield s
        await s.rollback()


@pytest_asyncio.fixture
async def restaurant(session: AsyncSession) -> Restaurant:
    r = await session.scalar(select(Restaurant).where(Restaurant.slug == "maple-street-grill"))
    assert r is not None
    await db.set_tenant(session, r.tenant_id)
    return await catalog.get_restaurant(session, r.id)


@pytest_asyncio.fixture
async def customer(session: AsyncSession, restaurant: Restaurant) -> Customer:
    wa_id = new_wa_id()
    return await conversations.upsert_customer(session, restaurant.tenant_id, wa_id=wa_id, name="Jordan")


@pytest_asyncio.fixture
async def conversation(session: AsyncSession, restaurant: Restaurant, customer: Customer) -> Conversation:
    from app.models import ChannelAccount

    account = await session.scalar(select(ChannelAccount).where(ChannelAccount.restaurant_id == restaurant.id))
    return await conversations.get_or_open_conversation(
        session,
        tenant_id=restaurant.tenant_id,
        restaurant_id=restaurant.id,
        customer=customer,
        channel="whatsapp",
        channel_account_id=account.id if account else None,
    )


class RecordingSender:
    """A channel sender that records what would be sent instead of calling a provider."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, OutboundMessage]] = []
        self.senders: list[str] = []
        self.accounts: list[SenderAccount] = []
        self.read: list[str] = []

    async def send(self, *, account: SenderAccount, recipient_id: str, message: OutboundMessage) -> SendResult:
        self.sent.append((recipient_id, message))
        self.senders.append(account.external_id)
        self.accounts.append(account)
        return SendResult(channel_message_id=f"SMout{uuid.uuid4().hex}", ok=True)

    async def send_template(
        self, *, account: SenderAccount, recipient_id: str, template_name: str, language: str, params: list[str]
    ) -> SendResult:
        return SendResult(channel_message_id=f"SMout{uuid.uuid4().hex}", ok=True)

    async def mark_read(self, *, account: SenderAccount, channel_message_id: str) -> None:
        self.read.append(channel_message_id)


@pytest_asyncio.fixture
async def harness(engine_ready: None) -> AsyncIterator[tuple[httpx.AsyncClient, ScriptedLLM, RecordingSender, object]]:
    """The app with a scripted model and a recording sender: (client, llm, sender, app)."""
    llm, sender = ScriptedLLM(), RecordingSender()
    app = create_app(llm=llm, sender=sender)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, llm, sender, app


# --- Tenants on their own Twilio subaccount ------------------------------------------------------

ADMIN_HEADERS = {"X-Admin-Api-Key": "test-admin-key"}


class InMemorySecretStore:
    """Stands in for AWS Secrets Manager: references look like ARNs, values stay in memory."""

    def __init__(self) -> None:
        self.values: dict[str, dict[str, str]] = {}
        self.reads: list[str] = []
        self.fail_writes = False

    @staticmethod
    def ref(name: str) -> str:
        return f"arn:aws:secretsmanager:us-east-1:000000000000:secret:{name}"

    async def get(self, ref: str) -> dict[str, str]:
        self.reads.append(ref)
        if ref not in self.values:
            raise SecretStoreError(f"Could not read secret {ref}: ResourceNotFoundException")
        return dict(self.values[ref])

    async def put(self, name: str, value: dict[str, str]) -> str:
        if self.fail_writes:
            raise SecretStoreError(f"Could not store secret {name}: AccessDeniedException")
        self.values[self.ref(name)] = dict(value)
        return self.ref(name)


@dataclass
class SubaccountTenant:
    """A tenant with one restaurant whose WhatsApp sender is on its own Twilio subaccount."""

    tenant_id: str
    restaurant_id: str
    channel_id: str
    account_sid: str
    auth_token: str
    number: str  # the sender's digits
    secret_ref: str

    @property
    def address(self) -> str:
        return f"whatsapp:+{self.number}"


def new_account_sid() -> str:
    return "AC" + uuid.uuid4().hex


def new_number(prefix: str = "1737") -> str:
    return prefix + str(uuid.uuid4().int)[:7]


def new_wa_id() -> str:
    """A WhatsApp id no earlier test can have committed.

    Several tests commit customers and conversations, and a customer's active conversation
    is reused by number, so a repeated number leaks one test's messages into another's.
    """
    return "1512555" + str(uuid.uuid4().int)[:7]


async def create_tenant(client: httpx.AsyncClient, name: str) -> tuple[str, str]:
    """Create a tenant and one restaurant through the platform API: (tenant_id, restaurant_id)."""
    tenant = await client.post("/v1/admin/tenants", headers=ADMIN_HEADERS, json={"name": name})
    assert tenant.status_code == 201, tenant.text
    restaurant = await client.post(
        "/v1/restaurants",
        headers=ADMIN_HEADERS,
        json={"tenant_id": tenant.json()["id"], "name": name, "slug": f"t-{uuid.uuid4().hex[:12]}"},
    )
    assert restaurant.status_code == 201, restaurant.text
    return tenant.json()["id"], restaurant.json()["id"]


async def create_subaccount_tenant(
    client: httpx.AsyncClient, secrets: InMemorySecretStore, name: str
) -> SubaccountTenant:
    """A tenant connected the way an operator does it by hand: credentials into the secret
    store first, then the sender through the admin API."""
    tenant_id, restaurant_id = await create_tenant(client, name)
    account_sid, auth_token, number = new_account_sid(), f"token-{uuid.uuid4().hex}", new_number()
    secret_ref = await secrets.put(
        f"pingora/tenants/{tenant_id}/twilio", {"account_sid": account_sid, "auth_token": auth_token}
    )
    channel = await client.post(
        f"/v1/restaurants/{restaurant_id}/channels",
        headers=ADMIN_HEADERS,
        json={"external_id": f"+{number}", "provider_account_sid": account_sid, "credentials_secret_arn": secret_ref},
    )
    assert channel.status_code == 201, channel.text
    assert channel.json()["provider_account_sid"] == account_sid
    return SubaccountTenant(
        tenant_id=tenant_id,
        restaurant_id=restaurant_id,
        channel_id=channel.json()["id"],
        account_sid=account_sid,
        auth_token=auth_token,
        number=number,
        secret_ref=secret_ref,
    )


@dataclass
class MultiTenantHarness:
    client: httpx.AsyncClient
    llm: ScriptedLLM
    sender: RecordingSender
    app: object
    secrets: InMemorySecretStore


@pytest_asyncio.fixture
async def tenants(engine_ready: None) -> AsyncIterator[MultiTenantHarness]:
    """The app with an in-memory secret store, for tests that connect subaccounts."""
    llm, sender, secrets = ScriptedLLM(), RecordingSender(), InMemorySecretStore()
    app = create_app(llm=llm, sender=sender, secret_store=secrets)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield MultiTenantHarness(client, llm, sender, app, secrets)
