"""Who may do what: principals, roles, permissions and tenant API keys.

Two kinds of caller reach the admin and staff API:

* the **platform operator**, with the shared ``ADMIN_API_KEY`` (``X-Admin-Api-Key``).
  It can act on every tenant and is the only one that creates tenants and connects
  WhatsApp senders, because those steps attach provider credentials to a tenant;
* a **tenant key** (``Authorization: Bearer pgr_...``), which belongs to one tenant, has
  one role, and can be limited to one restaurant.

A tenant key looks like ``pgr_<tenant id>_<secret>``. The tenant id in it is not a secret:
it lets the lookup run inside that tenant under row-level security, so even a bug in the
query below could not return another tenant's key. Only a SHA-256 hash of the whole key
is stored; the secret part is 256 random bits, so a fast hash is enough.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import set_tenant
from app.models import ApiKey, Restaurant, Role, Tenant, TenantStatus
from app.services.errors import NotFoundError, ValidationFailed

KEY_PREFIX = "pgr"
# last_used_at is informational; writing it on every request would be a write per read.
_LAST_USED_RESOLUTION = timedelta(minutes=1)


class Permission(StrEnum):
    RESTAURANT_READ = "restaurant:read"
    RESTAURANT_WRITE = "restaurant:write"  # profile, tax, hours, persona, settings, pause
    MENU_READ = "menu:read"
    MENU_WRITE = "menu:write"
    MENU_AVAILABILITY = "menu:availability"  # "86" an item
    ORDERS_READ = "orders:read"
    ORDERS_WRITE = "orders:write"  # accept, reject, ready, picked up, cancel
    CONVERSATIONS_READ = "conversations:read"
    CONVERSATIONS_WRITE = "conversations:write"  # reply as staff, hand back to the AI
    PRINTING_READ = "printing:read"
    PRINTING_OPERATE = "printing:operate"  # what a tablet does: claim, report, reprint
    PRINTING_MANAGE = "printing:manage"  # add, change and remove print stations
    CHANNELS_READ = "channels:read"
    CHANNELS_MANAGE = "channels:manage"  # platform only: binds provider credentials to a tenant
    API_KEYS_MANAGE = "api_keys:manage"
    INTEGRATIONS_READ = "integrations:read"  # see the POS connection and its health
    INTEGRATIONS_MANAGE = "integrations:manage"  # connect, configure and disconnect a POS


_STAFF = frozenset(
    {
        Permission.RESTAURANT_READ,
        Permission.MENU_READ,
        Permission.MENU_AVAILABILITY,
        Permission.ORDERS_READ,
        Permission.ORDERS_WRITE,
        Permission.CONVERSATIONS_READ,
        Permission.CONVERSATIONS_WRITE,
        Permission.PRINTING_READ,
        Permission.PRINTING_OPERATE,
    }
)
_MANAGER = _STAFF | {
    Permission.RESTAURANT_WRITE,
    Permission.MENU_WRITE,
    Permission.PRINTING_MANAGE,
    Permission.CHANNELS_READ,
    Permission.INTEGRATIONS_READ,
}
# Connecting a POS lets orders flow into the owner's own merchant account: owners only.
_OWNER = _MANAGER | {Permission.API_KEYS_MANAGE, Permission.INTEGRATIONS_MANAGE}

ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.STAFF: frozenset(_STAFF),
    Role.MANAGER: frozenset(_MANAGER),
    Role.OWNER: frozenset(_OWNER),
}
# Permissions about the tenant as a whole. A key limited to one restaurant never has them.
_TENANT_WIDE = frozenset({Permission.API_KEYS_MANAGE})


@dataclass(frozen=True)
class Principal:
    """The authenticated caller of one request."""

    is_platform: bool
    tenant_id: uuid.UUID | None = None
    role: Role | None = None
    restaurant_id: uuid.UUID | None = None  # set when the key is limited to one restaurant
    key_id: uuid.UUID | None = None

    def allows(self, permission: Permission) -> bool:
        if self.is_platform:
            return True
        if self.role is None:
            return False
        if self.restaurant_id is not None and permission in _TENANT_WIDE:
            return False
        return permission in ROLE_PERMISSIONS[self.role]

    def can_reach_tenant(self, tenant_id: uuid.UUID) -> bool:
        return self.is_platform or self.tenant_id == tenant_id

    def can_reach_restaurant(self, restaurant: Restaurant) -> bool:
        if self.is_platform:
            return True
        if self.tenant_id != restaurant.tenant_id:
            return False
        return self.restaurant_id is None or self.restaurant_id == restaurant.id


PLATFORM = Principal(is_platform=True)


def hash_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_key(tenant_id: uuid.UUID) -> str:
    return f"{KEY_PREFIX}_{tenant_id.hex}_{secrets.token_urlsafe(32)}"


def tenant_of_key(token: str) -> uuid.UUID | None:
    """The tenant a key claims to belong to, or None when it is not shaped like a key."""
    parts = token.split("_", 2)
    if len(parts) != 3 or parts[0] != KEY_PREFIX or len(parts[1]) != 32 or not parts[2]:
        return None
    try:
        return uuid.UUID(hex=parts[1])
    except ValueError:
        return None


async def authenticate_key(session: AsyncSession, token: str, *, now: datetime | None = None) -> Principal | None:
    """The principal for a tenant key, or None when the key is unknown, revoked or expired,
    or its tenant is suspended. Leaves ``session`` scoped to the key's tenant."""
    tenant_id = tenant_of_key(token)
    if tenant_id is None:
        return None
    now = now or datetime.now(UTC)
    await set_tenant(session, tenant_id)
    key = await session.scalar(select(ApiKey).where(ApiKey.tenant_id == tenant_id, ApiKey.key_hash == hash_key(token)))
    if key is None or key.revoked_at is not None:
        return None
    if key.expires_at is not None and key.expires_at <= now:
        return None
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None or tenant.status != TenantStatus.ACTIVE:
        return None
    if key.last_used_at is None or now - key.last_used_at > _LAST_USED_RESOLUTION:
        key.last_used_at = now
    return Principal(
        is_platform=False, tenant_id=tenant_id, role=Role(key.role), restaurant_id=key.restaurant_id, key_id=key.id
    )


async def create_key(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    name: str,
    role: Role,
    restaurant_id: uuid.UUID | None = None,
    expires_at: datetime | None = None,
) -> tuple[ApiKey, str]:
    """Create a key and return it with its token. The token is not stored and cannot be
    shown again."""
    await set_tenant(session, tenant_id)
    if restaurant_id is not None:
        restaurant = await session.scalar(
            select(Restaurant).where(Restaurant.tenant_id == tenant_id, Restaurant.id == restaurant_id)
        )
        if restaurant is None:
            raise ValidationFailed("restaurant_id is not a restaurant of this tenant")
    if expires_at is not None and expires_at <= datetime.now(UTC):
        raise ValidationFailed("expires_at must be in the future")
    token = new_key(tenant_id)
    key = ApiKey(
        tenant_id=tenant_id,
        name=name,
        role=role.value,
        restaurant_id=restaurant_id,
        key_hash=hash_key(token),
        expires_at=expires_at,
    )
    session.add(key)
    await session.flush()
    await session.refresh(key)
    return key, token


async def list_keys(session: AsyncSession, tenant_id: uuid.UUID) -> list[ApiKey]:
    await set_tenant(session, tenant_id)
    return list(await session.scalars(select(ApiKey).where(ApiKey.tenant_id == tenant_id).order_by(ApiKey.created_at)))


async def revoke_key(session: AsyncSession, tenant_id: uuid.UUID, key_id: uuid.UUID) -> ApiKey:
    await set_tenant(session, tenant_id)
    key = await session.scalar(select(ApiKey).where(ApiKey.tenant_id == tenant_id, ApiKey.id == key_id))
    if key is None:
        raise NotFoundError("API key not found")
    if key.revoked_at is None:
        key.revoked_at = datetime.now(UTC)
        await session.flush()
    return key
