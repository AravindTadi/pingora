"""API schemas for the Clover POS integration."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

CloverId = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9]+$")


class ConnectRequest(BaseModel):
    # When given, only this merchant may complete the authorization.
    expected_merchant_id: str | None = Field(None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9]+$")


class ConnectStarted(BaseModel):
    # Open in the owner's browser. It works once and only until ``expires_at``.
    authorize_url: str
    expires_at: datetime


class CloverSettingsUpdate(BaseModel):
    order_type_id: str | None = Field(None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9]+$")
    menu_mirror: bool | None = None
    create_orders: bool | None = None
    auto_print: bool | None = None
    active: bool | None = None


class MenuLinkRequest(BaseModel):
    menu_item_id: uuid.UUID
    pos_item_id: str = CloverId


class PosReprintRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=200)


class PosResolveRequest(BaseModel):
    resolution: Literal["attach", "requeue", "dismiss"]
    reason: str = Field(..., min_length=3, max_length=200)
    provider_order_id: str | None = Field(None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9]+$")
    # Required for "requeue": the caller looked in Clover and the order is not there.
    confirm_not_in_pos: bool = False
