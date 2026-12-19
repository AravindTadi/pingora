"""POS integration tables: the connection to a merchant's POS, the mirrored menu's id
mapping, and the durable record of every order sent to the POS.

``pos_connection`` is a routing table like ``channel_account``: a Clover webhook names a
merchant before any tenant is known, so it is not under row-level security and every query
filters on ``tenant_id`` explicitly. It never holds a token, only a reference into the
secret store. Every other table here is under row-level security.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDPrimaryKeyMixin


class PosProviderName(StrEnum):
    CLOVER = "clover"


class PosConnectionStatus(StrEnum):
    PENDING_SETUP = "pending_setup"  # authorized; order type, menu or activation still missing
    ACTIVE = "active"
    REAUTH_REQUIRED = "reauth_required"  # the owner must authorize again
    DISCONNECTED = "disconnected"


class PosCreateStatus(StrEnum):
    """Where the POS order stands. A transport error is never ``failed``: see UNKNOWN_OUTCOME."""

    QUEUED = "queued"
    SENDING = "sending"
    CREATED = "created"
    UNKNOWN_OUTCOME = "unknown_outcome"  # the create may have happened: reconcile, never resend
    FAILED = "failed_action_required"  # the POS refused it for good
    CANCELLED = "cancelled"  # the order was cancelled before anything was sent


class PosPrintStatus(StrEnum):
    NOT_REQUESTED = "not_requested"
    QUEUED = "queued"
    REQUESTING = "requesting"
    ACCEPTED = "accepted"  # the POS took the print request
    PRINTING = "printing"
    CONFIRMED = "confirmed"  # the POS reports every line printed; not proof a person holds paper
    FAILED = "failed"
    EXPIRED_UNCONFIRMED = "expired_unconfirmed"
    UNKNOWN_OUTCOME = "unknown_outcome"


class PosOperationType(StrEnum):
    CREATE_ORDER = "create_order"
    PRINT = "print"


class PosOperationStatus(StrEnum):
    QUEUED = "queued"
    IN_FLIGHT = "in_flight"  # durably marked before the request is sent
    SUCCEEDED = "succeeded"
    UNKNOWN_OUTCOME = "unknown_outcome"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PosConnection(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """One restaurant's link to one POS merchant (a physical location)."""

    __tablename__ = "pos_connection"
    __table_args__ = (
        UniqueConstraint("restaurant_id", "provider"),
        # A merchant is connected to one restaurant at a time, across all tenants.
        Index(
            "uq_pos_connection_merchant",
            "provider",
            "environment",
            "merchant_id",
            unique=True,
            postgresql_where=text("status <> 'disconnected'"),
        ),
    )

    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("restaurant.id", ondelete="CASCADE"), index=True, nullable=False
    )
    provider: Mapped[str] = mapped_column(String(20), default=PosProviderName.CLOVER, nullable=False)
    # "sandbox" or "production". A row is only ever used with the matching app configuration.
    environment: Mapped[str] = mapped_column(String(20), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default=PosConnectionStatus.PENDING_SETUP, nullable=False)
    # Where the tokens are: a secret store reference, never the tokens.
    credentials_secret_ref: Mapped[str | None] = mapped_column(String(2048))
    access_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refresh_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    token_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    merchant_name: Mapped[str | None] = mapped_column(String(200))
    currency: Mapped[str | None] = mapped_column(String(3))
    # The merchant's own pickup order type, chosen by the owner. Never shared across tenants.
    order_type_id: Mapped[str | None] = mapped_column(String(64))
    order_type_label: Mapped[str | None] = mapped_column(String(200))
    # Per-connection switches: {"menu_mirror": bool, "create_orders": bool, "auto_print": bool}.
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}", nullable=False)

    active_snapshot_version: Mapped[int | None] = mapped_column(Integer)
    menu_sync_status: Mapped[str] = mapped_column(String(20), default="never", nullable=False)
    last_menu_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    menu_sync_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verify_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    authorized_by: Mapped[str | None] = mapped_column(String(200))
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disconnected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PosOAuthAttempt(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """One "Connect Clover" click: single use, short lived, bound to a restaurant and to the
    browser that started it. Only a hash of its token is stored."""

    __tablename__ = "pos_oauth_attempt"

    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurant.id", ondelete="CASCADE"), nullable=False)
    provider: Mapped[str] = mapped_column(String(20), default=PosProviderName.CLOVER, nullable=False)
    environment: Mapped[str] = mapped_column(String(20), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expected_merchant_id: Mapped[str | None] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)  # pending|consumed|failed
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PosCatalogSnapshot(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """One complete read of the merchant's catalog. A failed read never replaces a good one."""

    __tablename__ = "pos_catalog_snapshot"
    __table_args__ = (UniqueConstraint("connection_id", "version"),)

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pos_connection.id", ondelete="CASCADE"), index=True, nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    item_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    issues: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PosMenuLink(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """Which POS object a menu row mirrors. ``kind`` is menu, category, item, group or option.

    Kept beside the menu tables instead of in them: the POS ids are the provider's, and a
    restaurant without a POS has no rows here.
    """

    __tablename__ = "pos_menu_link"
    __table_args__ = (
        UniqueConstraint("connection_id", "kind", "local_id"),
        Index("ix_pos_menu_link_pos", "connection_id", "kind", "pos_id"),
    )

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pos_connection.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    local_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    pos_id: Mapped[str] = mapped_column(String(64), nullable=False)


class PosOrderLink(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """An order's route to the POS, fixed when the customer confirmed. Its existence is the
    provider selection: an order with a row here never gets a standalone print job."""

    __tablename__ = "pos_order_link"
    __table_args__ = (
        UniqueConstraint("tenant_id", "order_id"),
        Index(
            "uq_pos_order_link_provider_order",
            "connection_id",
            "provider_order_id",
            unique=True,
            postgresql_where=text("provider_order_id IS NOT NULL"),
        ),
        Index("ix_pos_order_link_reconcile", "connection_id", "next_reconcile_at"),
    )

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pos_connection.id", ondelete="CASCADE"), nullable=False
    )
    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurant.id", ondelete="CASCADE"), nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("order.id", ondelete="CASCADE"), index=True, nullable=False)
    # Sent as the POS order's title: stable, not personal data, and how a create whose
    # answer was lost is found again.
    correlation_key: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_order_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(30), default=PosCreateStatus.QUEUED, nullable=False)
    print_status: Mapped[str] = mapped_column(String(30), default=PosPrintStatus.NOT_REQUESTED, nullable=False)
    # Set = a person has to look at this order (e.g. TOTAL_MISMATCH, CREATE_OUTCOME_UNKNOWN).
    action_required_reason: Mapped[str | None] = mapped_column(String(64))
    # The confirmed order in the provider's ids (PosOrderRequest), and its hash.
    request: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expected_total_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    # What the POS reported when last read. Never invented.
    provider_total_minor: Mapped[int | None] = mapped_column(Integer)
    provider_state: Mapped[str | None] = mapped_column(String(40))
    provider_payment_state: Mapped[str | None] = mapped_column(String(40))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    print_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    print_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_reconcile_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reconcile_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PosOperation(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """One request that changes something in the POS. The unique key stops a second local
    job; only reconciliation can say whether the POS already did it."""

    __tablename__ = "pos_operation"
    __table_args__ = (
        UniqueConstraint("connection_id", "operation_type", "dedupe_key"),
        Index("ix_pos_operation_due", "connection_id", "status", "next_attempt_at"),
    )

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pos_connection.id", ondelete="CASCADE"), nullable=False
    )
    order_link_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pos_order_link.id", ondelete="CASCADE"), index=True, nullable=False
    )
    operation_type: Mapped[str] = mapped_column(String(20), nullable=False)
    kind: Mapped[str] = mapped_column(String(10), default="auto", nullable=False)  # auto | manual
    dedupe_key: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default=PosOperationStatus.QUEUED, nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_id: Mapped[str | None] = mapped_column(String(64))  # the POS order id, or the print event id
    last_http_status: Mapped[int | None] = mapped_column(Integer)
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(Text)  # why a person asked for a manual operation
    actor: Mapped[str | None] = mapped_column(String(200))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PosAuditLog(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """Who did what to a POS connection or a POS order. Details are codes, never payloads."""

    __tablename__ = "pos_audit_log"

    connection_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("pos_connection.id", ondelete="SET NULL"))
    order_id: Mapped[uuid.UUID | None] = mapped_column()
    actor: Mapped[str] = mapped_column(String(200), nullable=False)
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
