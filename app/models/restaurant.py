"""Tenant, Restaurant, OperatingHours and ChannelAccount.

``tenant``, ``restaurant`` and ``channel_account`` are routing tables: they are read
before a tenant is known (for example to map a WhatsApp sender number to a restaurant)
so they are not under row-level security. Everything else is.
"""

from __future__ import annotations

import uuid
from datetime import datetime, time
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.channels.types import SenderAccount
from app.models.base import Base, TenantMixin, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.menu import Menu


class TenantStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


class Tenant(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "tenant"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    plan: Mapped[str] = mapped_column(String(50), default="mvp", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default=TenantStatus.ACTIVE, nullable=False)

    restaurants: Mapped[list[Restaurant]] = relationship(back_populates="tenant")


class FulfillmentType(StrEnum):
    PICKUP = "pickup"
    DELIVERY = "delivery"  # phase 2
    DINE_IN = "dine_in"  # phase 2


class Restaurant(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "restaurant"
    __table_args__ = (
        CheckConstraint("tax_rate_bps >= 0 AND tax_rate_bps <= 10000", name="tax_rate_range"),
        CheckConstraint("prep_time_minutes > 0", name="prep_time_positive"),
    )

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(String(32))
    email: Mapped[str | None] = mapped_column(String(320))

    address_line1: Mapped[str | None] = mapped_column(String(200))
    address_line2: Mapped[str | None] = mapped_column(String(200))
    city: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str | None] = mapped_column(String(50))
    postal_code: Mapped[str | None] = mapped_column(String(20))
    country: Mapped[str] = mapped_column(String(2), default="US", nullable=False)

    timezone: Mapped[str] = mapped_column(String(64), default="America/Chicago", nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="USD", nullable=False)
    # Sales tax in basis points: 825 = 8.25%. Integer math only, never floats.
    tax_rate_bps: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    order_modes: Mapped[list[str]] = mapped_column(
        ARRAY(String(20)), default=lambda: [FulfillmentType.PICKUP.value], nullable=False
    )
    prep_time_minutes: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    is_accepting_orders: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Free-form, tenant-specific configuration (policies, staff alert numbers, model id
    # overrides). Tenant behaviour lives in configuration, never in code branches.
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Assistant tone and greeting, e.g. {"name": "Rosie", "tone": "warm, upbeat"}.
    ai_persona: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

    tenant: Mapped[Tenant] = relationship(back_populates="restaurants")
    hours: Mapped[list[OperatingHours]] = relationship(
        back_populates="restaurant", cascade="all, delete-orphan", order_by="OperatingHours.day_of_week"
    )
    menus: Mapped[list[Menu]] = relationship(back_populates="restaurant", cascade="all, delete-orphan")


class OperatingHours(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """Weekly opening hours. ``day_of_week`` follows ISO: 0 = Monday ... 6 = Sunday.

    ``closes_at`` earlier than ``opens_at`` means the window crosses midnight.
    """

    __tablename__ = "operating_hours"
    __table_args__ = (CheckConstraint("day_of_week BETWEEN 0 AND 6", name="day_of_week_range"),)

    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("restaurant.id", ondelete="CASCADE"), index=True, nullable=False
    )
    day_of_week: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    opens_at: Mapped[time] = mapped_column(Time, nullable=False)
    closes_at: Mapped[time] = mapped_column(Time, nullable=False)

    restaurant: Mapped[Restaurant] = relationship(back_populates="hours")


class ChannelType(StrEnum):
    WHATSAPP = "whatsapp"


class ChannelAccountStatus(StrEnum):
    ACTIVE = "active"
    # Provisioning has started (subaccount created) but the sender is not registered yet.
    PENDING = "pending"
    DISABLED = "disabled"


class ChannelAccount(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """A connected messaging number. Routes inbound messages to a restaurant.

    A row with ``provider_account_sid`` belongs to a Twilio subaccount: its webhooks are
    verified with, and its messages are sent with, that subaccount's own credentials
    (``credentials_secret_arn``). A row without it is on the platform's own Twilio account
    from the environment, which is how the Twilio Sandbox is connected.
    """

    __tablename__ = "channel_account"
    __table_args__ = (
        UniqueConstraint("channel", "external_id"),
        CheckConstraint(
            "provider_account_sid IS NULL OR provider_account_sid ~ '^AC[0-9a-fA-F]{32}$'",
            name="provider_account_sid_format",
        ),
        # A subaccount is never used with the platform's credentials.
        CheckConstraint(
            "provider_account_sid IS NULL OR credentials_secret_arn IS NOT NULL",
            name="subaccount_has_credentials",
        ),
    )

    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("restaurant.id", ondelete="CASCADE"), index=True, nullable=False
    )
    channel: Mapped[str] = mapped_column(String(20), default=ChannelType.WHATSAPP, nullable=False)
    # For WhatsApp: the sender's number as digits with country code (Twilio), or the
    # phone_number_id Meta sends in every webhook. It is how a webhook finds its restaurant.
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    display_phone: Mapped[str | None] = mapped_column(String(32))
    # The Twilio (sub)account that owns this sender: "AC" + 32 hex characters. A webhook is
    # routed here only when its AccountSid equals this value. One subaccount belongs to
    # exactly one tenant (a database trigger refuses anything else).
    provider_account_sid: Mapped[str | None] = mapped_column(String(34), index=True)
    # A reference to this account's credentials in the secret store (an AWS Secrets Manager
    # ARN), never the credentials themselves.
    credentials_secret_arn: Mapped[str | None] = mapped_column(String(2048))
    # What onboarding learned from the provider: {"sender_sid", "sender_status", "waba_id"}.
    provider_metadata: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default=ChannelAccountStatus.ACTIVE, nullable=False)

    def sender_account(self) -> SenderAccount:
        """What a channel adapter needs to send from, or verify a webhook for, this number."""
        return SenderAccount(
            external_id=self.external_id,
            provider_account_id=self.provider_account_sid,
            credentials_ref=self.credentials_secret_arn,
        )
