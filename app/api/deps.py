"""FastAPI dependencies: database sessions, admin auth and restaurant scoping."""

from __future__ import annotations

import secrets
import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Path, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.session import get_sessionmaker, set_tenant
from app.models import Restaurant


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


async def require_admin(
    settings: SettingsDep,
    x_admin_api_key: Annotated[str | None, Header()] = None,
) -> None:
    """MVP auth: a shared admin key. Production replaces this with Cognito JWTs carrying
    tenant_id and role, checked against the restaurant in the path."""
    expected = settings.admin_api_key.get_secret_value()
    if not x_admin_api_key or not secrets.compare_digest(x_admin_api_key, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing X-Admin-Api-Key")


async def get_scoped_restaurant(
    session: SessionDep,
    restaurant_id: Annotated[uuid.UUID, Path()],
    _: Annotated[None, Depends(require_admin)],
) -> Restaurant:
    """Load the restaurant in the path and scope the DB session to its tenant (RLS)."""
    restaurant = await session.scalar(select(Restaurant).where(Restaurant.id == restaurant_id))
    if restaurant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Restaurant not found")
    await set_tenant(session, restaurant.tenant_id)
    return restaurant


RestaurantDep = Annotated[Restaurant, Depends(get_scoped_restaurant)]
AdminDep = Annotated[None, Depends(require_admin)]


def get_app_state(request: Request):  # type: ignore[no-untyped-def]
    return request.app.state
