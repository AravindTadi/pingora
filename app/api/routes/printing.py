"""Staff API: receipt print stations, the print job queue a tablet polls, and reprints."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.deps import PrintingManage, PrintingOperate, PrintingRead, SessionDep
from app.models import PrintJob, PrintStation
from app.schemas.printing import (
    ClaimRequest,
    PrintJobOut,
    PrintResult,
    PrintStationCreate,
    PrintStationOut,
    PrintStationUpdate,
    ReceiptOut,
    ReprintRequest,
)
from app.services import printing
from app.services.errors import DomainError

router = APIRouter(prefix="/v1/restaurants/{restaurant_id}", tags=["printing"])


def _http(exc: DomainError) -> HTTPException:
    # "code" repeats "error" so clients can read either key.
    return HTTPException(exc.http_status, {**exc.to_dict(), "code": exc.code})


def _job_out(job: PrintJob, receipt: dict[str, Any] | None = None) -> PrintJobOut:
    out = PrintJobOut.model_validate(job)
    if receipt is not None:
        out.receipt = ReceiptOut.model_validate(receipt)
    return out


@router.get("/print-stations", response_model=list[PrintStationOut])
async def list_print_stations(restaurant: PrintingRead, session: SessionDep) -> list[PrintStation]:
    return await printing.list_stations(session, restaurant)


@router.post("/print-stations", response_model=PrintStationOut, status_code=201)
async def create_print_station(
    body: PrintStationCreate, restaurant: PrintingManage, session: SessionDep
) -> PrintStation:
    return await printing.create_station(session, restaurant, name=body.name, paper_width_mm=body.paper_width_mm)


@router.patch("/print-stations/{station_id}", response_model=PrintStationOut)
async def update_print_station(
    station_id: uuid.UUID, body: PrintStationUpdate, restaurant: PrintingManage, session: SessionDep
) -> PrintStation:
    try:
        station = await printing.get_station(session, restaurant, station_id)
    except DomainError as exc:
        raise _http(exc) from exc
    return await printing.update_station(session, station, body.model_dump(exclude_unset=True))


@router.delete("/print-stations/{station_id}", status_code=204)
async def delete_print_station(station_id: uuid.UUID, restaurant: PrintingManage, session: SessionDep) -> Response:
    try:
        station = await printing.get_station(session, restaurant, station_id)
    except DomainError as exc:
        raise _http(exc) from exc
    await printing.delete_station(session, station)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/print-stations/{station_id}/claim", response_model=list[PrintJobOut])
async def claim_print_jobs(
    station_id: uuid.UUID, restaurant: PrintingOperate, session: SessionDep, body: ClaimRequest | None = None
) -> list[PrintJobOut]:
    """The tablet polls this. Each job comes with its receipt and must be answered with a result."""
    try:
        claimed = await printing.claim(session, restaurant, station_id, limit=body.limit if body else 5)
    except DomainError as exc:
        raise _http(exc) from exc
    return [_job_out(job, receipt) for job, receipt in claimed]


@router.post("/print-jobs/{job_id}/result", response_model=PrintJobOut)
async def report_print_result(
    job_id: uuid.UUID, body: PrintResult, restaurant: PrintingOperate, session: SessionDep
) -> PrintJobOut:
    try:
        job = await printing.report_result(
            session, restaurant, job_id, station_id=body.station_id, ok=body.ok, error=body.error
        )
    except DomainError as exc:
        raise _http(exc) from exc
    return _job_out(job)


@router.get("/print-jobs", response_model=list[PrintJobOut])
async def list_print_jobs(
    restaurant: PrintingRead,
    session: SessionDep,
    order_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[PrintJobOut]:
    return [_job_out(job) for job in await printing.list_jobs(session, restaurant, order_id=order_id, limit=limit)]


@router.post("/orders/{order_id}/print", response_model=list[PrintJobOut], status_code=201)
async def reprint_order(
    order_id: uuid.UUID, restaurant: PrintingOperate, session: SessionDep, body: ReprintRequest | None = None
) -> list[PrintJobOut]:
    try:
        jobs = await printing.reprint(session, restaurant, order_id, station_id=body.station_id if body else None)
    except DomainError as exc:
        raise _http(exc) from exc
    return [_job_out(job) for job in jobs]


@router.get("/orders/{order_id}/receipt", response_model=ReceiptOut)
async def order_receipt(order_id: uuid.UUID, restaurant: PrintingRead, session: SessionDep) -> dict[str, Any]:
    try:
        return await printing.receipt_for_order(session, restaurant, order_id)
    except DomainError as exc:
        raise _http(exc) from exc
