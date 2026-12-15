"""PrintStation (a tablet with a receipt printer) and PrintJob (one receipt to print on one station)."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDPrimaryKeyMixin


class PrintJobReason(StrEnum):
    NEW_ORDER = "new_order"
    REPRINT = "reprint"


class PrintJobStatus(StrEnum):
    PENDING = "pending"
    CLAIMED = "claimed"
    PRINTED = "printed"
    FAILED = "failed"


class PrintStation(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "print_station"
    __table_args__ = (CheckConstraint("paper_width_mm IN (58, 80)", name="paper_width_allowed"),)

    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("restaurant.id", ondelete="CASCADE"), index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Off = the station only prints when staff ask for a reprint.
    auto_print: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    paper_width_mm: Mapped[int] = mapped_column(Integer, default=80, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PrintJob(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """Owned by the server so a receipt is never lost: a station claims a job, prints it and
    reports back. A claim that is never reported expires and the job is handed out again."""

    __tablename__ = "print_job"
    __table_args__ = (
        # One automatic job per order per station, however often order placement is retried.
        UniqueConstraint("tenant_id", "dedupe_key"),
        Index("ix_print_job_claim", "station_id", "status", "created_at"),
    )

    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurant.id", ondelete="CASCADE"), nullable=False)
    station_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("print_station.id", ondelete="CASCADE"), nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("order.id", ondelete="CASCADE"), index=True, nullable=False)
    # Copied from the order so job lists never need a join.
    order_number: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(20), default=PrintJobReason.NEW_ORDER, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default=PrintJobStatus.PENDING, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(500))
    dedupe_key: Mapped[str] = mapped_column(String(200), nullable=False)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    printed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
