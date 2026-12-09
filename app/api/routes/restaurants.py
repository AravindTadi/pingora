"""Admin API: tenants, restaurants, hours, pause and channel accounts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.api.deps import AdminDep, RestaurantDep, SessionDep
from app.db.session import set_tenant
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
)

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
async def list_restaurants(session: SessionDep, _: AdminDep) -> list[Restaurant]:
    return list(
        await session.scalars(select(Restaurant).options(selectinload(Restaurant.hours)).order_by(Restaurant.name))
    )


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
async def get_restaurant(restaurant: RestaurantDep, session: SessionDep) -> Restaurant:
    return await _reload(session, restaurant.id)


@router.patch("/restaurants/{restaurant_id}", response_model=RestaurantOut)
async def update_restaurant(body: RestaurantUpdate, restaurant: RestaurantDep, session: SessionDep) -> Restaurant:
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(restaurant, key, value)
    await session.flush()
    return await _reload(session, restaurant.id)


@router.put("/restaurants/{restaurant_id}/hours", response_model=list[HoursEntry])
async def set_hours(body: list[HoursEntry], restaurant: RestaurantDep, session: SessionDep) -> list[HoursEntry]:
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
async def pause_ordering(body: PauseRequest, restaurant: RestaurantDep, session: SessionDep) -> Restaurant:
    """Pause new orders for N minutes when the kitchen is slammed (0 resumes)."""
    restaurant.paused_until = datetime.now(UTC) + timedelta(minutes=body.minutes) if body.minutes else None
    await session.flush()
    return await _reload(session, restaurant.id)


@router.get("/restaurants/{restaurant_id}/channels", response_model=list[ChannelAccountOut])
async def list_channels(restaurant: RestaurantDep, session: SessionDep) -> list[ChannelAccount]:
    return list(await session.scalars(select(ChannelAccount).where(ChannelAccount.restaurant_id == restaurant.id)))


@router.post("/restaurants/{restaurant_id}/channels", response_model=ChannelAccountOut, status_code=201)
async def add_channel(body: ChannelAccountCreate, restaurant: RestaurantDep, session: SessionDep) -> ChannelAccount:
    await set_tenant(session, restaurant.tenant_id)
    account = ChannelAccount(
        tenant_id=restaurant.tenant_id,
        restaurant_id=restaurant.id,
        channel=body.channel,
        external_id=body.external_id,
        display_phone=body.display_phone,
    )
    session.add(account)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "This number is already connected") from exc
    return account
