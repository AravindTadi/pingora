"""Async engine, session factory and tenant scoping.

Tenant isolation is enforced twice:

1. Every service query filters on ``tenant_id`` explicitly.
2. Postgres row-level security policies compare ``tenant_id`` with the
   ``app.tenant_id`` setting. :func:`set_tenant` stores the tenant on the session and
   an ``after_begin`` hook runs ``set_config('app.tenant_id', ..., true)`` at the start
   of every transaction, so a forgotten ``WHERE tenant_id`` returns nothing instead of
   leaking another tenant's rows.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.config import Settings, get_settings

_TENANT_KEY = "tenant_id"

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def create_engine(settings: Settings, *, admin: bool = False) -> AsyncEngine:
    url = settings.database_admin_url if admin else settings.database_url
    assert url is not None
    return create_async_engine(
        url,
        echo=settings.database_echo,
        pool_size=settings.database_pool_size,
        pool_pre_ping=True,
    )


def init_engine(settings: Settings | None = None) -> async_sessionmaker[AsyncSession]:
    global _engine, _sessionmaker
    settings = settings or get_settings()
    _engine = create_engine(settings)
    _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _sessionmaker


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    if _sessionmaker is None:
        return init_engine()
    return _sessionmaker


async def dispose_engine() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None


async def set_tenant(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Scope this session to a tenant. Applies to the current and every later transaction."""
    session.info[_TENANT_KEY] = str(tenant_id)
    if session.in_transaction():
        # Apply immediately to the already-open transaction as well.
        await session.execute(text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)})


def current_tenant(session: AsyncSession) -> uuid.UUID | None:
    value = session.info.get(_TENANT_KEY)
    return uuid.UUID(value) if value else None


@event.listens_for(Session, "after_begin")
def _apply_tenant_setting(session: Session, transaction, connection) -> None:  # type: ignore[no-untyped-def]
    tenant_id = session.info.get(_TENANT_KEY)
    if tenant_id and connection.dialect.name == "postgresql":
        connection.execute(text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": tenant_id})


@asynccontextmanager
async def session_scope(tenant_id: uuid.UUID | None = None) -> AsyncIterator[AsyncSession]:
    """A session that commits on success and rolls back on error."""
    async with get_sessionmaker()() as session:
        if tenant_id is not None:
            await set_tenant(session, tenant_id)
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
