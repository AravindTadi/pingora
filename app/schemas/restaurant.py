"""API schemas for restaurants, hours, menus and items."""

from __future__ import annotations

import uuid
from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.access import Role


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- Tenants & restaurants -----------------------------------------------------------------


class TenantCreate(BaseModel):
    name: str = Field(..., max_length=200)
    plan: str = "mvp"


class TenantOut(ORMModel):
    id: uuid.UUID
    name: str
    plan: str
    status: str
    created_at: datetime


class RestaurantBase(BaseModel):
    name: str = Field(..., max_length=200)
    description: str | None = None
    phone: str | None = None
    email: str | None = None
    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    state: str | None = Field(None, max_length=50)
    postal_code: str | None = None
    country: str = Field("US", min_length=2, max_length=2)
    timezone: str = "America/Chicago"
    currency: str = Field("USD", min_length=3, max_length=3)
    tax_rate_bps: int = Field(0, ge=0, le=10000, description="Sales tax in basis points: 825 = 8.25%")
    prep_time_minutes: int = Field(20, gt=0, le=240)
    is_accepting_orders: bool = True
    settings: dict[str, Any] = Field(default_factory=dict)
    ai_persona: dict[str, Any] = Field(default_factory=dict)

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown timezone {value!r}") from exc
        return value


class RestaurantCreate(RestaurantBase):
    tenant_id: uuid.UUID
    slug: str = Field(..., pattern=r"^[a-z0-9-]{2,100}$")


class RestaurantUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    phone: str | None = None
    email: str | None = None
    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    timezone: str | None = None
    tax_rate_bps: int | None = Field(None, ge=0, le=10000)
    prep_time_minutes: int | None = Field(None, gt=0, le=240)
    is_accepting_orders: bool | None = None
    settings: dict[str, Any] | None = None
    ai_persona: dict[str, Any] | None = None

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, value: str | None) -> str | None:
        if value is not None:
            ZoneInfo(value)
        return value


class HoursEntry(BaseModel):
    day_of_week: int = Field(..., ge=0, le=6, description="0 = Monday ... 6 = Sunday")
    opens_at: time
    closes_at: time


class RestaurantOut(ORMModel, RestaurantBase):
    id: uuid.UUID
    tenant_id: uuid.UUID
    slug: str
    paused_until: datetime | None
    hours: list[HoursEntry] = []


class PauseRequest(BaseModel):
    minutes: int = Field(..., ge=0, le=24 * 60, description="0 resumes ordering immediately")


def _sender_digits(value: str) -> str:
    return "".join(ch for ch in value.strip().removeprefix("whatsapp:") if ch in "0123456789")


class ChannelAccountCreate(BaseModel):
    external_id: str = Field(
        ...,
        description=(
            "The WhatsApp sender that receives customer messages. With Twilio: the sender's number, "
            "e.g. 'whatsapp:+14155238886' or '+14155238886'. With the Meta Cloud API: the "
            "phone_number_id. Stored as digits only."
        ),
    )
    display_phone: str | None = None
    channel: str = "whatsapp"
    provider_account_sid: str | None = Field(
        None,
        pattern=r"^AC[0-9a-fA-F]{32}$",
        description=(
            "The Twilio subaccount that owns this sender. Leave empty for a sender on the platform "
            "Twilio account, such as the Sandbox."
        ),
    )
    credentials_secret_arn: str | None = Field(
        None,
        max_length=2048,
        description=(
            "Where the subaccount's credentials are stored: an AWS Secrets Manager ARN whose value is "
            '{"account_sid": "AC...", "auth_token": "..."}. Required with provider_account_sid. '
            "The credentials themselves are never sent to this API."
        ),
    )

    @field_validator("external_id")
    @classmethod
    def _digits_only(cls, value: str) -> str:
        """Store one spelling of the sender, the one webhooks are matched against."""
        digits = _sender_digits(value)
        if not 5 <= len(digits) <= 32:
            raise ValueError("external_id must be a WhatsApp number or phone_number_id (5 to 32 digits)")
        return digits

    @model_validator(mode="after")
    def _subaccount_needs_credentials(self) -> ChannelAccountCreate:
        if bool(self.provider_account_sid) != bool(self.credentials_secret_arn):
            raise ValueError("provider_account_sid and credentials_secret_arn must be given together")
        return self


class WhatsAppOnboardRequest(BaseModel):
    """What Meta Embedded Signup returns for a restaurant's number."""

    phone_number: str = Field(..., description="The number to connect, e.g. '+15125550142'. Stored as digits only.")
    waba_id: str = Field(..., pattern=r"^[0-9]{5,32}$", description="The restaurant's WhatsApp Business Account id.")
    display_name: str = Field(..., min_length=1, max_length=100, description="The WhatsApp profile name.")
    display_phone: str | None = Field(None, max_length=32)

    @field_validator("phone_number")
    @classmethod
    def _e164_digits(cls, value: str) -> str:
        digits = _sender_digits(value)
        if not 5 <= len(digits) <= 15:
            raise ValueError("phone_number must be a phone number with country code (5 to 15 digits)")
        return digits


class ChannelAccountOut(ORMModel):
    id: uuid.UUID
    channel: str
    external_id: str
    display_phone: str | None
    status: str
    # The Twilio subaccount SID is an identifier, not a secret. The credentials reference
    # is deliberately not returned.
    provider_account_sid: str | None = None
    provider_metadata: dict[str, Any] = {}


# --- API keys ---------------------------------------------------------------------------------


class ApiKeyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100, description="Who or what uses it, e.g. 'Kitchen tablet'.")
    role: Role
    restaurant_id: uuid.UUID | None = Field(None, description="Limit the key to one restaurant of the tenant.")
    expires_at: datetime | None = None


class ApiKeyOut(ORMModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    name: str
    role: str
    restaurant_id: uuid.UUID | None
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None


class ApiKeyCreated(ApiKeyOut):
    token: str = Field(..., description="The key itself. Shown once: only a hash is stored.")


class WhoAmI(BaseModel):
    kind: str  # "platform" or "tenant"
    tenant_id: uuid.UUID | None
    restaurant_id: uuid.UUID | None
    role: str | None
    permissions: list[str]


# --- Menu -------------------------------------------------------------------------------------


class MenuCreate(BaseModel):
    name: str
    description: str | None = None
    is_active: bool = True
    sort_order: int = 0


class MenuUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    is_active: bool | None = None
    sort_order: int | None = None


class CategoryCreate(BaseModel):
    name: str
    description: str | None = None
    sort_order: int = 0


class CategoryUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    sort_order: int | None = None


class OptionIn(BaseModel):
    # Set when editing an existing option, so it keeps its identity even if renamed.
    id: uuid.UUID | None = None
    name: str = Field(..., max_length=100)
    price_delta_minor: int = 0
    is_default: bool = False
    is_available: bool = True
    sort_order: int = 0


class OptionGroupIn(BaseModel):
    id: uuid.UUID | None = None
    name: str = Field(..., max_length=100)
    min_select: int = Field(0, ge=0)
    max_select: int = Field(1, ge=1)
    sort_order: int = 0
    options: list[OptionIn] = Field(default_factory=list)


class ItemCreate(BaseModel):
    category_id: uuid.UUID
    code: str = Field(..., pattern=r"^[A-Za-z0-9-]{1,16}$")
    name: str = Field(..., max_length=200)
    description: str | None = None
    price_minor: int = Field(..., ge=0, description="Price in cents")
    tags: list[str] = Field(default_factory=list)
    allergens: list[str] = Field(default_factory=list)
    calories: int | None = Field(None, ge=0)
    image_url: str | None = None
    is_available: bool = True
    sort_order: int = 0
    option_groups: list[OptionGroupIn] = Field(default_factory=list)


class ItemUpdate(BaseModel):
    category_id: uuid.UUID | None = None
    name: str | None = None
    description: str | None = None
    price_minor: int | None = Field(None, ge=0)
    tags: list[str] | None = None
    allergens: list[str] | None = None
    calories: int | None = None
    image_url: str | None = None
    is_available: bool | None = None
    sort_order: int | None = None
    option_groups: list[OptionGroupIn] | None = Field(
        None,
        description=(
            "The complete list of option groups. Groups and options are matched to the existing ones by id, "
            "else by name, and updated in place; those missing from the list are removed."
        ),
    )


class AvailabilityUpdate(BaseModel):
    is_available: bool


class OptionOut(ORMModel):
    id: uuid.UUID
    name: str
    price_delta_minor: int
    is_default: bool
    is_available: bool
    sort_order: int


class OptionGroupOut(ORMModel):
    id: uuid.UUID
    name: str
    min_select: int
    max_select: int
    sort_order: int
    options: list[OptionOut]


class ItemOut(ORMModel):
    id: uuid.UUID
    category_id: uuid.UUID
    code: str
    name: str
    description: str | None
    price_minor: int
    currency: str
    tags: list[str]
    allergens: list[str]
    calories: int | None
    image_url: str | None
    is_available: bool
    is_archived: bool
    sort_order: int
    option_groups: list[OptionGroupOut]


class CategoryOut(ORMModel):
    id: uuid.UUID
    menu_id: uuid.UUID
    name: str
    description: str | None
    sort_order: int
    items: list[ItemOut] = []


class MenuOut(ORMModel):
    id: uuid.UUID
    name: str
    description: str | None
    is_active: bool
    sort_order: int
    categories: list[CategoryOut] = []
