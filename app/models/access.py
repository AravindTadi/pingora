"""API keys for the admin and staff API, one tenant each, with a role."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, UUIDPrimaryKeyMixin


class Role(StrEnum):
    OWNER = "owner"  # everything inside the tenant, including its API keys
    MANAGER = "manager"  # menu, hours, settings, print stations, plus everything staff can do
    STAFF = "staff"  # the kitchen: orders, conversations, printing, "86" an item


class ApiKey(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """A credential for one tenant. Only a SHA-256 hash of the key is stored.

    Under row-level security like every business table: the key itself names its tenant,
    so the lookup runs inside that tenant and can never return another tenant's key.
    """

    __tablename__ = "api_key"
    __table_args__ = (CheckConstraint("role IN ('owner', 'manager', 'staff')", name="role_allowed"),)

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    # Set to limit the key to one restaurant of the tenant (a kitchen tablet, for example).
    restaurant_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("restaurant.id", ondelete="CASCADE"))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
