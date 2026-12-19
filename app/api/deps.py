"""FastAPI dependencies: database sessions, authentication, authorization and tenant scoping.

Every route under ``/v1/restaurants/{restaurant_id}`` takes one of the ``*Restaurant``
dependencies below. Each one authenticates the caller, checks that the restaurant is one
the caller may reach, checks the permission the route needs, and scopes the database
session to the restaurant's tenant (row-level security).
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Path, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.session import get_sessionmaker, set_tenant
from app.models import Restaurant, Tenant
from app.services import access
from app.services.access import Permission, Principal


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

_UNAUTHENTICATED = "Send X-Admin-Api-Key (platform) or Authorization: Bearer <tenant API key>"


async def get_principal(
    session: SessionDep,
    settings: SettingsDep,
    x_admin_api_key: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> Principal:
    """Authenticate the caller: the platform key, or a tenant API key."""
    if x_admin_api_key is not None:
        expected = settings.admin_api_key.get_secret_value()
        if x_admin_api_key and secrets.compare_digest(x_admin_api_key.encode(), expected.encode()):
            return access.PLATFORM
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid X-Admin-Api-Key")
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            principal = await access.authenticate_key(session, token.strip())
            if principal is not None:
                return principal
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Invalid or expired API key", headers={"WWW-Authenticate": "Bearer"}
        )
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, _UNAUTHENTICATED, headers={"WWW-Authenticate": "Bearer"})


PrincipalDep = Annotated[Principal, Depends(get_principal)]


async def require_admin(principal: PrincipalDep) -> None:
    """Platform operations: tenants, restaurant creation and WhatsApp onboarding."""
    if not principal.is_platform:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This operation needs the platform admin key")


def _forbidden(permission: Permission) -> HTTPException:
    return HTTPException(status.HTTP_403_FORBIDDEN, f"This API key does not have the '{permission.value}' permission")


def restaurant_with(permission: Permission) -> Callable[..., Awaitable[Restaurant]]:
    """A dependency that loads the restaurant in the path for a caller holding ``permission``."""

    async def scoped_restaurant(
        session: SessionDep,
        restaurant_id: Annotated[uuid.UUID, Path()],
        principal: PrincipalDep,
    ) -> Restaurant:
        restaurant = await session.scalar(select(Restaurant).where(Restaurant.id == restaurant_id))
        # Another tenant's restaurant answers exactly like one that does not exist.
        if restaurant is None or not principal.can_reach_restaurant(restaurant):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Restaurant not found")
        if not principal.allows(permission):
            raise _forbidden(permission)
        await set_tenant(session, restaurant.tenant_id)
        return restaurant

    return scoped_restaurant


def tenant_with(permission: Permission) -> Callable[..., Awaitable[Tenant]]:
    """A dependency that loads the tenant in the path for a caller holding ``permission``."""

    async def scoped_tenant(
        session: SessionDep,
        tenant_id: Annotated[uuid.UUID, Path()],
        principal: PrincipalDep,
    ) -> Tenant:
        tenant = await session.get(Tenant, tenant_id) if principal.can_reach_tenant(tenant_id) else None
        if tenant is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")
        if not principal.allows(permission):
            raise _forbidden(permission)
        await set_tenant(session, tenant.id)
        return tenant

    return scoped_tenant


AdminDep = Annotated[None, Depends(require_admin)]

RestaurantRead = Annotated[Restaurant, Depends(restaurant_with(Permission.RESTAURANT_READ))]
RestaurantWrite = Annotated[Restaurant, Depends(restaurant_with(Permission.RESTAURANT_WRITE))]
MenuRead = Annotated[Restaurant, Depends(restaurant_with(Permission.MENU_READ))]
MenuWrite = Annotated[Restaurant, Depends(restaurant_with(Permission.MENU_WRITE))]
MenuAvailability = Annotated[Restaurant, Depends(restaurant_with(Permission.MENU_AVAILABILITY))]
OrdersRead = Annotated[Restaurant, Depends(restaurant_with(Permission.ORDERS_READ))]
OrdersWrite = Annotated[Restaurant, Depends(restaurant_with(Permission.ORDERS_WRITE))]
ConversationsRead = Annotated[Restaurant, Depends(restaurant_with(Permission.CONVERSATIONS_READ))]
ConversationsWrite = Annotated[Restaurant, Depends(restaurant_with(Permission.CONVERSATIONS_WRITE))]
PrintingRead = Annotated[Restaurant, Depends(restaurant_with(Permission.PRINTING_READ))]
PrintingOperate = Annotated[Restaurant, Depends(restaurant_with(Permission.PRINTING_OPERATE))]
PrintingManage = Annotated[Restaurant, Depends(restaurant_with(Permission.PRINTING_MANAGE))]
ChannelsRead = Annotated[Restaurant, Depends(restaurant_with(Permission.CHANNELS_READ))]
ChannelsManage = Annotated[Restaurant, Depends(restaurant_with(Permission.CHANNELS_MANAGE))]
IntegrationsRead = Annotated[Restaurant, Depends(restaurant_with(Permission.INTEGRATIONS_READ))]
IntegrationsManage = Annotated[Restaurant, Depends(restaurant_with(Permission.INTEGRATIONS_MANAGE))]

ApiKeysTenant = Annotated[Tenant, Depends(tenant_with(Permission.API_KEYS_MANAGE))]


def get_app_state(request: Request):  # type: ignore[no-untyped-def]
    return request.app.state
