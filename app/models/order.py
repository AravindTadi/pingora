"""Order, OrderItem, OrderStatusHistory and the transactional Outbox."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    inspect,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.conversation import Customer


class OrderStatus(StrEnum):
    PLACED = "placed"
    CONFIRMED = "confirmed"
    PREPARING = "preparing"
    READY = "ready"
    COMPLETED = "completed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


class PaymentStatus(StrEnum):
    UNPAID = "unpaid"
    PAID = "paid"


class PaymentMethod(StrEnum):
    PAY_AT_PICKUP = "pay_at_pickup"


class Actor(StrEnum):
    CUSTOMER = "customer"
    STAFF = "staff"
    SYSTEM = "system"
    AI = "ai"


class Order(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "order"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key"),
        UniqueConstraint("restaurant_id", "business_date", "order_number"),
        Index("ix_order_kitchen_board", "tenant_id", "restaurant_id", "status", "created_at"),
        CheckConstraint("total_minor >= 0", name="total_non_negative"),
    )

    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurant.id"), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customer.id"), nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("conversation.id", ondelete="SET NULL"))
    # Short number shown to humans, unique per restaurant per local business day.
    order_number: Mapped[int] = mapped_column(Integer, nullable=False)
    business_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default=OrderStatus.PLACED, nullable=False)
    fulfillment_type: Mapped[str] = mapped_column(String(20), default="pickup", nullable=False)

    currency: Mapped[str] = mapped_column(String(3), default="USD", nullable=False)
    subtotal_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    tax_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    fees_minor: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_minor: Mapped[int] = mapped_column(Integer, nullable=False)

    payment_status: Mapped[str] = mapped_column(String(20), default=PaymentStatus.UNPAID, nullable=False)
    payment_method: Mapped[str] = mapped_column(String(30), default=PaymentMethod.PAY_AT_PICKUP, nullable=False)
    requested_pickup_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pickup_eta: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    customer_name: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)
    status_reason: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    # Optimistic locking: two staff taps at once cannot double-transition an order.
    version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    __mapper_args__ = {"version_id_col": version}

    items: Mapped[list[OrderItem]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="OrderItem.position"
    )
    history: Mapped[list[OrderStatusHistory]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="OrderStatusHistory.created_at"
    )
    customer: Mapped[Customer] = relationship()

    @property
    def customer_phone(self) -> str | None:
        # Never lazy-load here: this is read while serializing, outside the async greenlet.
        if "customer" in inspect(self).unloaded:
            return None
        return self.customer.phone_e164


class OrderItem(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """Names and prices are copied at purchase time so menu edits never rewrite history."""

    __tablename__ = "order_item"

    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("order.id", ondelete="CASCADE"), index=True, nullable=False)
    menu_item_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("menu_item.id", ondelete="SET NULL"))
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    name_snapshot: Mapped[str] = mapped_column(String(200), nullable=False)
    unit_price_minor: Mapped[int] = mapped_column(Integer, nullable=False)  # base + option deltas
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    # [{"group": "Doneness", "option": "Medium", "price_delta_minor": 0}, ...]
    options_snapshot: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    special_instructions: Mapped[str | None] = mapped_column(Text)
    line_total_minor: Mapped[int] = mapped_column(Integer, nullable=False)

    order: Mapped[Order] = relationship(back_populates="items")


class OrderStatusHistory(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """Audit trail for every state-machine transition."""

    __tablename__ = "order_status_history"

    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("order.id", ondelete="CASCADE"), index=True, nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(20))
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    actor: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    order: Mapped[Order] = relationship(back_populates="history")


class OutboxEvent(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """Domain events written in the same transaction as the state change they describe.

    A relay publishes them (in-process for the MVP, EventBridge later) so an event is never
    lost even if the publisher is briefly unavailable.
    """

    __tablename__ = "outbox_event"
    __table_args__ = (Index("ix_outbox_unpublished", "published_at", "created_at"),)

    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    aggregate_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
