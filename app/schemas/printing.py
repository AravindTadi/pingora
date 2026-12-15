"""API schemas for print stations, print jobs and receipts."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


PaperWidth = Literal[80, 58]


class PrintStationCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    paper_width_mm: PaperWidth = 80


class PrintStationUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=80)
    enabled: bool | None = None
    auto_print: bool | None = None
    paper_width_mm: PaperWidth | None = None


class PrintStationOut(ORMModel):
    id: uuid.UUID
    name: str
    enabled: bool
    auto_print: bool
    paper_width_mm: int
    last_seen_at: datetime | None
    created_at: datetime


class ClaimRequest(BaseModel):
    limit: int = Field(5, ge=1, le=10)


class PrintResult(BaseModel):
    station_id: uuid.UUID
    ok: bool
    error: str | None = Field(None, max_length=500)


class ReprintRequest(BaseModel):
    station_id: uuid.UUID | None = None


class ReceiptRestaurant(BaseModel):
    name: str
    address: str | None
    phone: str | None


class ReceiptOption(BaseModel):
    group: str
    option: str
    price_delta_minor: int


class ReceiptItem(BaseModel):
    quantity: int
    name: str
    unit_price_minor: int
    line_total_minor: int
    options: list[ReceiptOption]
    special_instructions: str | None


class ReceiptOut(BaseModel):
    restaurant: ReceiptRestaurant
    order_id: uuid.UUID
    order_number: int
    placed_at: datetime
    placed_at_local: str
    pickup_at_local: str | None
    fulfillment_type: str
    customer_name: str | None
    customer_phone: str | None
    items: list[ReceiptItem]
    notes: str | None
    currency: str
    subtotal_minor: int
    tax_minor: int
    fees_minor: int
    total_minor: int
    payment_status: Literal["unpaid", "paid"]
    payment_method: str
    is_reprint: bool


class PrintJobOut(ORMModel):
    id: uuid.UUID
    order_id: uuid.UUID
    station_id: uuid.UUID
    order_number: int
    reason: Literal["new_order", "reprint"]
    status: Literal["pending", "claimed", "printed", "failed"]
    attempts: int
    last_error: str | None
    created_at: datetime
    printed_at: datetime | None
    receipt: ReceiptOut | None = None
