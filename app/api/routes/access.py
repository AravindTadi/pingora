"""API keys for a tenant's own staff and devices, and a way for a caller to see what it is."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Response, status

from app.api.deps import ApiKeysTenant, PrincipalDep, SessionDep
from app.models import ApiKey
from app.schemas.restaurant import ApiKeyCreate, ApiKeyCreated, ApiKeyOut, WhoAmI
from app.services import access
from app.services.access import Permission
from app.services.errors import DomainError

router = APIRouter(prefix="/v1", tags=["access"])


@router.get("/auth/whoami", response_model=WhoAmI)
async def whoami(principal: PrincipalDep) -> WhoAmI:
    return WhoAmI(
        kind="platform" if principal.is_platform else "tenant",
        tenant_id=principal.tenant_id,
        restaurant_id=principal.restaurant_id,
        role=principal.role.value if principal.role else None,
        permissions=sorted(p.value for p in Permission if principal.allows(p)),
    )


@router.post("/tenants/{tenant_id}/api-keys", response_model=ApiKeyCreated, status_code=status.HTTP_201_CREATED)
async def create_api_key(body: ApiKeyCreate, tenant: ApiKeysTenant, session: SessionDep) -> ApiKeyCreated:
    """Create a key for this tenant. The platform operator creates a tenant's first owner
    key; owners create the rest. The token in the answer is shown this once."""
    try:
        key, token = await access.create_key(
            session,
            tenant.id,
            name=body.name,
            role=body.role,
            restaurant_id=body.restaurant_id,
            expires_at=body.expires_at,
        )
    except DomainError as exc:
        raise HTTPException(exc.http_status, exc.message) from exc
    return ApiKeyCreated(**ApiKeyOut.model_validate(key).model_dump(), token=token)


@router.get("/tenants/{tenant_id}/api-keys", response_model=list[ApiKeyOut])
async def list_api_keys(tenant: ApiKeysTenant, session: SessionDep) -> list[ApiKey]:
    return await access.list_keys(session, tenant.id)


@router.delete("/tenants/{tenant_id}/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(key_id: uuid.UUID, tenant: ApiKeysTenant, session: SessionDep) -> Response:
    """Revoke a key. It stops working at once and stays listed, for the record."""
    try:
        await access.revoke_key(session, tenant.id, key_id)
    except DomainError as exc:
        raise HTTPException(exc.http_status, exc.message) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
