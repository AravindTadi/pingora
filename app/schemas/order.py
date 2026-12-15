"""API schemas for orders and conversations."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models import OrderStatus


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class OrderItemOut(ORMModel):
    id: uuid.UUID
    menu_item_id: uuid.UUID | None
    name_snapshot: str
    unit_price_minor: int
    quantity: int
    options_snapshot: list[dict[str, Any]]
    special_instructions: str | None
    line_total_minor: int


class OrderHistoryOut(ORMModel):
    from_status: str | None
    to_status: str
    actor: str
    reason: str | None
    created_at: datetime


class OrderSummaryOut(ORMModel):
    id: uuid.UUID
    order_number: int
    business_date: date
    status: str
    customer_name: str | None
    total_minor: int
    currency: str
    pickup_eta: datetime | None
    created_at: datetime
    version: int


class OrderOut(OrderSummaryOut):
    restaurant_id: uuid.UUID
    customer_id: uuid.UUID
    customer_phone: str | None = None
    fulfillment_type: str
    subtotal_minor: int
    tax_minor: int
    fees_minor: int
    payment_status: str
    payment_method: str
    requested_pickup_at: datetime | None
    notes: str | None
    status_reason: str | None
    items: list[OrderItemOut]
    history: list[OrderHistoryOut]


class TransitionRequest(BaseModel):
    to: OrderStatus
    version: int = Field(..., description="The order version you last saw (optimistic locking)")
    eta_minutes: int | None = Field(None, ge=1, le=240, description="When accepting: minutes until ready")
    reason: str | None = Field(None, max_length=500)


class ConversationOut(ORMModel):
    id: uuid.UUID
    customer_id: uuid.UUID
    channel: str
    status: str
    needs_human: bool
    ai_paused: bool
    handoff_reason: str | None
    last_inbound_at: datetime | None
    created_at: datetime


class MessageOut(ORMModel):
    id: uuid.UUID
    seq: int
    direction: str
    role: str
    content: dict[str, Any]
    llm_message: dict[str, Any] | None
    delivery_status: str | None
    created_at: datetime


class StaffReply(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)
