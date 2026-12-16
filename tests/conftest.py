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
        "LLM_PROVIDER": "fake",
        "RUN_BACKGROUND_WORKERS": "false",
        # The sample restaurant listens on the Twilio Sandbox number.
        "SEED_TWILIO_WHATSAPP_NUMBER": "whatsapp:+14155238886",
    }
)

import httpx  # noqa: E402

from app.ai.fake_llm import ScriptedLLM  # noqa: E402
from app.channels.types import OutboundMessage, SendResult  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import session as db  # noqa: E402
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
    wa_id = "1512555" + str(uuid.uuid4().int)[:4]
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
        self.read: list[str] = []

    async def send(self, *, account_external_id: str, recipient_id: str, message: OutboundMessage) -> SendResult:
        self.sent.append((recipient_id, message))
        self.senders.append(account_external_id)
        return SendResult(channel_message_id=f"SMout{uuid.uuid4().hex}", ok=True)

    async def send_template(
        self, *, account_external_id: str, recipient_id: str, template_name: str, language: str, params: list[str]
    ) -> SendResult:
        return SendResult(channel_message_id=f"SMout{uuid.uuid4().hex}", ok=True)

    async def mark_read(self, *, account_external_id: str, channel_message_id: str) -> None:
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
