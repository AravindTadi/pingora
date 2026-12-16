"""Admin API: tenants, restaurants, hours, pause and channel accounts.

Creating tenants and restaurants and connecting WhatsApp senders are platform operations
(``X-Admin-Api-Key``). Everything else also accepts a tenant API key with the right role.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.api.deps import (
    AdminDep,
    ChannelsManage,
    ChannelsRead,
    PrincipalDep,
    RestaurantRead,
    RestaurantWrite,
    SessionDep,
    SettingsDep,
)
from app.models import ChannelAccount, OperatingHours, Restaurant, Tenant
from app.schemas.restaurant import (
    ChannelAccountCreate,
    ChannelAccountOut,
    HoursEntry,
    PauseRequest,
    RestaurantCreate,
    RestaurantOut,
    RestaurantUpdate,
    TenantCreate,
    TenantOut,
    WhatsAppOnboardRequest,
)
from app.services import onboarding
from app.services.errors import DomainError

router = APIRouter(prefix="/v1", tags=["restaurants"])


async def _reload(session: SessionDep, restaurant_id) -> Restaurant:  # type: ignore[no-untyped-def]
    restaurant = await session.scalar(
        select(Restaurant)
        .options(selectinload(Restaurant.hours))
        .where(Restaurant.id == restaurant_id)
        .execution_options(populate_existing=True)
    )
    assert restaurant is not None
    return restaurant


@router.post("/admin/tenants", response_model=TenantOut, status_code=status.HTTP_201_CREATED)
async def create_tenant(body: TenantCreate, session: SessionDep, _: AdminDep) -> Tenant:
    tenant = Tenant(name=body.name, plan=body.plan)
    session.add(tenant)
    await session.flush()
    await session.refresh(tenant)
    return tenant


@router.get("/admin/tenants", response_model=list[TenantOut])
async def list_tenants(session: SessionDep, _: AdminDep) -> list[Tenant]:
    return list(await session.scalars(select(Tenant).order_by(Tenant.created_at)))


@router.get("/restaurants", response_model=list[RestaurantOut])
async def list_restaurants(session: SessionDep, principal: PrincipalDep) -> list[Restaurant]:
    """Every restaurant for the platform operator; a tenant key sees only what it can reach."""
    query = select(Restaurant).options(selectinload(Restaurant.hours)).order_by(Restaurant.name)
    if not principal.is_platform:
        # restaurant is a routing table outside row-level security: filter explicitly.
        query = query.where(Restaurant.tenant_id == principal.tenant_id)
        if principal.restaurant_id is not None:
            query = query.where(Restaurant.id == principal.restaurant_id)
    return list(await session.scalars(query))


@router.post("/restaurants", response_model=RestaurantOut, status_code=status.HTTP_201_CREATED)
async def create_restaurant(body: RestaurantCreate, session: SessionDep, _: AdminDep) -> Restaurant:
    if await session.get(Tenant, body.tenant_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")
    restaurant = Restaurant(**body.model_dump(), order_modes=["pickup"])
    session.add(restaurant)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Slug already in use") from exc
    return await _reload(session, restaurant.id)


@router.get("/restaurants/{restaurant_id}", response_model=RestaurantOut)
async def get_restaurant(restaurant: RestaurantRead, session: SessionDep) -> Restaurant:
    return await _reload(session, restaurant.id)


@router.patch("/restaurants/{restaurant_id}", response_model=RestaurantOut)
async def update_restaurant(body: RestaurantUpdate, restaurant: RestaurantWrite, session: SessionDep) -> Restaurant:
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(restaurant, key, value)
    await session.flush()
    return await _reload(session, restaurant.id)


@router.put("/restaurants/{restaurant_id}/hours", response_model=list[HoursEntry])
async def set_hours(body: list[HoursEntry], restaurant: RestaurantWrite, session: SessionDep) -> list[HoursEntry]:
    """Replace the weekly schedule. Several entries per day are allowed (e.g. lunch and dinner)."""
    await session.execute(
        delete(OperatingHours).where(
            OperatingHours.tenant_id == restaurant.tenant_id, OperatingHours.restaurant_id == restaurant.id
        )
    )
    for entry in body:
        session.add(OperatingHours(tenant_id=restaurant.tenant_id, restaurant_id=restaurant.id, **entry.model_dump()))
    await session.flush()
    return body


@router.post("/restaurants/{restaurant_id}/pause", response_model=RestaurantOut)
async def pause_ordering(body: PauseRequest, restaurant: RestaurantWrite, session: SessionDep) -> Restaurant:
    """Pause new orders for N minutes when the kitchen is slammed (0 resumes)."""
    restaurant.paused_until = datetime.now(UTC) + timedelta(minutes=body.minutes) if body.minutes else None
    await session.flush()
    return await _reload(session, restaurant.id)


@router.get("/restaurants/{restaurant_id}/channels", response_model=list[ChannelAccountOut])
async def list_channels(restaurant: ChannelsRead, session: SessionDep) -> list[ChannelAccount]:
    return list(
        await session.scalars(
            select(ChannelAccount)
            .where(ChannelAccount.tenant_id == restaurant.tenant_id, ChannelAccount.restaurant_id == restaurant.id)
            .order_by(ChannelAccount.created_at)
        )
    )


@router.post("/restaurants/{restaurant_id}/channels", response_model=ChannelAccountOut, status_code=201)
async def add_channel(
    body: ChannelAccountCreate, request: Request, restaurant: ChannelsManage, session: SessionDep, settings: SettingsDep
) -> ChannelAccount:
    """Connect a sender that already exists: the Sandbox, or a Twilio subaccount whose
    credentials are already in the secret store. Platform operators only."""
    try:
        return await onboarding.connect_sender(
            session,
            restaurant,
            settings=settings,
            credentials=request.app.state.twilio_credentials,
            external_id=body.external_id,
            display_phone=body.display_phone,
            channel=body.channel,
            provider_account_sid=body.provider_account_sid,
            credentials_secret_arn=body.credentials_secret_arn,
        )
    except DomainError as exc:
        raise HTTPException(exc.http_status, exc.message) from exc


@router.post("/restaurants/{restaurant_id}/channels/whatsapp/onboard", response_model=ChannelAccountOut)
async def onboard_whatsapp(
    body: WhatsAppOnboardRequest, request: Request, restaurant: ChannelsManage, session: SessionDep
) -> ChannelAccount:
    """Provision a restaurant's own WhatsApp number: create the tenant's Twilio subaccount
    if it has none, store its credentials, and register the sender. Safe to call again
    after a failure. Platform operators only."""
    service: onboarding.WhatsAppOnboarding | None = request.app.state.whatsapp_onboarding
    if service is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "WhatsApp onboarding is only available with the Twilio provider")
    try:
        return await service.onboard(
            session,
            restaurant,
            onboarding.SenderRequest(
                phone_number=body.phone_number,
                waba_id=body.waba_id,
                display_name=body.display_name,
                display_phone=body.display_phone,
            ),
        )
    except DomainError as exc:
        raise HTTPException(exc.http_status, exc.to_dict()) from exc
