"""Customer, Conversation, Message and Cart."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDPrimaryKeyMixin


class Customer(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "customer"
    __table_args__ = (UniqueConstraint("tenant_id", "phone_e164"),)

    phone_e164: Mapped[str] = mapped_column(String(20), nullable=False)
    wa_id: Mapped[str | None] = mapped_column(String(32), index=True)
    name: Mapped[str | None] = mapped_column(String(200))
    language: Mapped[str] = mapped_column(String(10), default="en", nullable=False)
    marketing_opt_in: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    notes: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)


class ConversationStatus(StrEnum):
    ACTIVE = "active"
    CLOSED = "closed"


class Conversation(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "conversation"
    __table_args__ = (Index("ix_conversation_lookup", "restaurant_id", "customer_id", "status"),)

    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurant.id", ondelete="CASCADE"), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customer.id", ondelete="CASCADE"), nullable=False)
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    channel_account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("channel_account.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(20), default=ConversationStatus.ACTIVE, nullable=False)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    summary: Mapped[str | None] = mapped_column(Text)
    # Small structured state, e.g. the pending order-confirmation fingerprint.
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Human handoff: when set, the AI stays quiet until staff resume it.
    needs_human: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ai_paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    handoff_reason: Mapped[str | None] = mapped_column(Text)

    customer: Mapped[Customer] = relationship()


class MessageDirection(StrEnum):
    INBOUND = "in"  # from the customer, as received on the channel
    OUTBOUND = "out"  # to the customer, as sent on the channel
    INTERNAL = "internal"  # LLM transcript entries (prompts, tool calls, tool results)


class MessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"
    STAFF = "staff"
    SYSTEM = "system"


class Message(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """One entry in a conversation.

    Channel messages (in/out) carry ``content`` in a channel-neutral shape. LLM
    transcript entries additionally carry ``llm_message``: the exact Messages API
    message (role + content blocks, including thinking blocks) so history can be replayed
    to the model byte-for-byte on later turns.
    """

    __tablename__ = "message"
    __table_args__ = (
        UniqueConstraint("tenant_id", "channel_message_id"),
        Index("ix_message_conversation_seq", "conversation_id", "seq"),
    )

    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False, unique=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversation.id", ondelete="CASCADE"), nullable=False
    )
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    llm_message: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    channel_message_id: Mapped[str | None] = mapped_column(String(128))
    delivery_status: Mapped[str | None] = mapped_column(String(20))
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Cart(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """The customer's in-progress order. Lines reference menu ids only; prices are always
    recomputed from the menu by the pricing engine, never stored from model output."""

    __tablename__ = "cart"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversation.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurant.id", ondelete="CASCADE"), nullable=False)
    # [{"line_id": "...", "menu_item_id": "...", "quantity": 2, "option_ids": [...],
    #   "special_instructions": "..."}]
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    fulfillment_type: Mapped[str] = mapped_column(String(20), default="pickup", nullable=False)
    pickup_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # None = ASAP
    pickup_time_set: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    customer_name: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Bumped each time the cart is turned into an order; part of the order idempotency key.
    generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
