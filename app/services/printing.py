"""Receipt printing: print stations, the server-owned job queue and the receipt content.

Delivery is at least once. A station claims jobs, prints them and reports the result; a
claim that is never reported (tablet closed, Bluetooth dropped mid-print) expires and the
job is handed out again, so a receipt can print twice but is never silently lost.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Order, PrintJob, PrintJobReason, PrintJobStatus, PrintStation, Restaurant
from app.services import hours
from app.services.errors import DomainError, NotFoundError

CLAIM_TTL = timedelta(seconds=120)
MAX_ATTEMPTS = 5
# A tablet that was off for days must not print its whole backlog when it comes back.
AUTO_PRINT_MAX_AGE = timedelta(hours=12)
EXPIRED_ERROR = "Expired before printing"


class NoPrintStation(DomainError):
    code = "NO_PRINT_STATION"
    http_status = 409


# --- Stations -------------------------------------------------------------------------------


async def list_stations(session: AsyncSession, restaurant: Restaurant) -> list[PrintStation]:
    return list(
        await session.scalars(
            select(PrintStation)
            .where(PrintStation.tenant_id == restaurant.tenant_id, PrintStation.restaurant_id == restaurant.id)
            .order_by(PrintStation.created_at)
        )
    )


async def get_station(session: AsyncSession, restaurant: Restaurant, station_id: uuid.UUID) -> PrintStation:
    station = await session.scalar(
        select(PrintStation).where(
            PrintStation.tenant_id == restaurant.tenant_id,
            PrintStation.restaurant_id == restaurant.id,
            PrintStation.id == station_id,
        )
    )
    if station is None:
        raise NotFoundError("Print station not found", code="PRINT_STATION_NOT_FOUND")
    return station


async def create_station(
    session: AsyncSession, restaurant: Restaurant, *, name: str, paper_width_mm: int = 80
) -> PrintStation:
    station = PrintStation(
        tenant_id=restaurant.tenant_id, restaurant_id=restaurant.id, name=name, paper_width_mm=paper_width_mm
    )
    session.add(station)
    await session.flush()
    return station


async def update_station(session: AsyncSession, station: PrintStation, changes: dict[str, Any]) -> PrintStation:
    for field in ("name", "enabled", "auto_print", "paper_width_mm"):
        if changes.get(field) is not None:
            setattr(station, field, changes[field])
    await session.flush()
    return station


async def delete_station(session: AsyncSession, station: PrintStation) -> None:
    # The station's jobs go with it (ON DELETE CASCADE).
    await session.delete(station)
    await session.flush()


# --- Jobs -----------------------------------------------------------------------------------


def _job(order: Order, station: PrintStation, reason: PrintJobReason) -> PrintJob:
    if reason is PrintJobReason.NEW_ORDER:
        dedupe_key = f"order:{order.id}:station:{station.id}"
    else:
        dedupe_key = f"reprint:{uuid.uuid4()}"
    return PrintJob(
        tenant_id=order.tenant_id,
        restaurant_id=order.restaurant_id,
        station_id=station.id,
        order_id=order.id,
        order_number=order.order_number,
        reason=reason,
        status=PrintJobStatus.PENDING,
        attempts=0,
        dedupe_key=dedupe_key,
    )


async def enqueue_for_new_order(session: AsyncSession, order: Order) -> list[PrintJob]:
    """One automatic job per station that prints new orders. Runs in the order's transaction."""
    stations = await session.scalars(
        select(PrintStation)
        .where(
            PrintStation.tenant_id == order.tenant_id,
            PrintStation.restaurant_id == order.restaurant_id,
            PrintStation.enabled.is_(True),
            PrintStation.auto_print.is_(True),
        )
        # Holds off a concurrent delete of the station until this transaction ends; otherwise
        # the job insert would hit the foreign key and take the whole order down with it.
        .with_for_update(key_share=True, read=True)
    )
    jobs = [_job(order, station, PrintJobReason.NEW_ORDER) for station in stations]
    if jobs:
        session.add_all(jobs)
        await session.flush()
    return jobs


async def _load_order(session: AsyncSession, restaurant: Restaurant, order_id: uuid.UUID) -> Order:
    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.customer))
        .where(Order.tenant_id == restaurant.tenant_id, Order.restaurant_id == restaurant.id, Order.id == order_id)
    )
    if order is None:
        raise NotFoundError("Order not found", code="ORDER_NOT_FOUND")
    return order


async def claim(
    session: AsyncSession, restaurant: Restaurant, station_id: uuid.UUID, *, limit: int = 5, now: datetime | None = None
) -> list[tuple[PrintJob, dict[str, Any]]]:
    """Hand the station its next jobs, oldest first, each with the receipt to print."""
    now = now or datetime.now(UTC)
    station = await get_station(session, restaurant, station_id)
    station.last_seen_at = now
    if not station.enabled:
        await session.flush()
        return []
    unclaimed = or_(
        PrintJob.status == PrintJobStatus.PENDING,
        and_(PrintJob.status == PrintJobStatus.CLAIMED, PrintJob.claimed_at < now - CLAIM_TTL),
    )
    # Reprints are asked for by staff, so only automatic jobs go stale.
    await session.execute(
        update(PrintJob)
        .where(
            PrintJob.tenant_id == restaurant.tenant_id,
            PrintJob.station_id == station.id,
            PrintJob.reason == PrintJobReason.NEW_ORDER,
            PrintJob.created_at < now - AUTO_PRINT_MAX_AGE,
            unclaimed,
        )
        .values(status=PrintJobStatus.FAILED, last_error=EXPIRED_ERROR, claimed_at=None)
        .execution_options(synchronize_session=False)
    )
    jobs = list(
        await session.scalars(
            select(PrintJob)
            .where(
                PrintJob.tenant_id == restaurant.tenant_id,
                PrintJob.station_id == station.id,
                unclaimed,
            )
            .order_by(PrintJob.created_at, PrintJob.id)
            .limit(limit)
            # Two tabs polling for the same station must not both get the same job.
            .with_for_update(skip_locked=True)
        )
    )
    for job in jobs:
        job.status = PrintJobStatus.CLAIMED
        job.claimed_at = now
    await session.flush()
    if not jobs:
        return []
    orders = {
        o.id: o
        for o in await session.scalars(
            select(Order)
            .options(selectinload(Order.items), selectinload(Order.customer))
            .where(Order.tenant_id == restaurant.tenant_id, Order.id.in_({j.order_id for j in jobs}))
        )
    }
    return [
        (job, build_receipt(orders[job.order_id], restaurant, is_reprint=job.reason == PrintJobReason.REPRINT))
        for job in jobs
    ]


async def report_result(
    session: AsyncSession,
    restaurant: Restaurant,
    job_id: uuid.UUID,
    *,
    station_id: uuid.UUID,
    ok: bool,
    error: str | None = None,
    now: datetime | None = None,
) -> PrintJob:
    job = await session.scalar(
        select(PrintJob)
        .where(
            PrintJob.tenant_id == restaurant.tenant_id,
            PrintJob.restaurant_id == restaurant.id,
            PrintJob.id == job_id,
            PrintJob.station_id == station_id,
        )
        .with_for_update()
    )
    if job is None:
        raise NotFoundError("Print job not found", code="PRINT_JOB_NOT_FOUND")
    if job.status == PrintJobStatus.PRINTED:
        return job
    if ok:
        job.status = PrintJobStatus.PRINTED
        job.printed_at = now or datetime.now(UTC)
    elif job.status != PrintJobStatus.CLAIMED:
        # A repeated or late failure report (the tablet retried its request, or the job already
        # failed for good) must not count as another attempt.
        return job
    else:
        job.attempts += 1
        job.last_error = (error or "Unknown error")[:500]
        job.status = PrintJobStatus.FAILED if job.attempts >= MAX_ATTEMPTS else PrintJobStatus.PENDING
    job.claimed_at = None
    await session.flush()
    return job


async def reprint(
    session: AsyncSession, restaurant: Restaurant, order_id: uuid.UUID, *, station_id: uuid.UUID | None = None
) -> list[PrintJob]:
    """Queue the order's receipt again on one station, or on every enabled station."""
    order = await _load_order(session, restaurant, order_id)
    if station_id is not None:
        stations = [await get_station(session, restaurant, station_id)]
    else:
        stations = await list_stations(session, restaurant)
    # A disabled station never claims, so a job for it would sit in the queue forever.
    stations = [s for s in stations if s.enabled]
    if not stations:
        raise NoPrintStation("No printer is set up for this restaurant")
    jobs = [_job(order, station, PrintJobReason.REPRINT) for station in stations]
    session.add_all(jobs)
    await session.flush()
    return jobs


async def list_jobs(
    session: AsyncSession, restaurant: Restaurant, *, order_id: uuid.UUID | None = None, limit: int = 50
) -> list[PrintJob]:
    query = (
        select(PrintJob)
        .where(PrintJob.tenant_id == restaurant.tenant_id, PrintJob.restaurant_id == restaurant.id)
        .order_by(PrintJob.created_at.desc(), PrintJob.id)
        .limit(limit)
    )
    if order_id is not None:
        query = query.where(PrintJob.order_id == order_id)
    return list(await session.scalars(query))


# --- Receipt --------------------------------------------------------------------------------


def _local_stamp(restaurant: Restaurant, moment: datetime) -> str:
    """ "Dec 9, 6:05 PM" in the restaurant's own timezone."""
    local = hours.local_now(restaurant, moment)
    return f"{local:%b} {local.day}, {hours.format_time(local)}"


def _address(restaurant: Restaurant) -> str | None:
    region = " ".join(p for p in (restaurant.state, restaurant.postal_code) if p)
    locality = ", ".join(p for p in (restaurant.city, region) if p)
    return ", ".join(p for p in (restaurant.address_line1, restaurant.address_line2, locality) if p) or None


def build_receipt(order: Order, restaurant: Restaurant, *, is_reprint: bool = False) -> dict[str, Any]:
    """Everything a receipt shows. ``order`` needs ``items`` and ``customer`` already loaded."""
    customer = order.customer
    return {
        "restaurant": {"name": restaurant.name, "address": _address(restaurant), "phone": restaurant.phone},
        "order_id": order.id,
        "order_number": order.order_number,
        "placed_at": order.created_at,
        "placed_at_local": _local_stamp(restaurant, order.created_at),
        "pickup_at_local": _local_stamp(restaurant, order.pickup_eta) if order.pickup_eta else None,
        "fulfillment_type": order.fulfillment_type,
        "customer_name": order.customer_name or customer.name,
        "customer_phone": customer.phone_e164,
        "items": [
            {
                "quantity": item.quantity,
                "name": item.name_snapshot,
                "unit_price_minor": item.unit_price_minor,
                "line_total_minor": item.line_total_minor,
                "options": [
                    {
                        "group": o.get("group") or "",
                        "option": o.get("option") or "",
                        "price_delta_minor": o.get("price_delta_minor") or 0,
                    }
                    for o in item.options_snapshot
                ],
                "special_instructions": item.special_instructions,
            }
            for item in order.items
        ],
        "notes": order.notes,
        "currency": order.currency,
        "subtotal_minor": order.subtotal_minor,
        "tax_minor": order.tax_minor,
        "fees_minor": order.fees_minor,
        "total_minor": order.total_minor,
        "payment_status": order.payment_status,
        "payment_method": order.payment_method,
        "is_reprint": is_reprint,
    }


async def receipt_for_order(session: AsyncSession, restaurant: Restaurant, order_id: uuid.UUID) -> dict[str, Any]:
    return build_receipt(await _load_order(session, restaurant, order_id), restaurant)
