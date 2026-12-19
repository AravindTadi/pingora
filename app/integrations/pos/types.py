"""Provider-neutral POS contract: capabilities, errors and the objects that cross the boundary.

Nothing here knows about Clover. Money is integer minor units; external ids are strings.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any, Protocol


class Capability(StrEnum):
    MENU_SYNC = "menu_sync"
    QUOTE = "quote"
    CREATE_ORDER = "create_order"
    PRINT = "print"


class Execution(StrEnum):
    """What is known about a failed request on the provider's side."""

    NOT_EXECUTED = "not_executed"  # the provider refused it, or it never left
    UNKNOWN = "unknown"  # it may have been carried out: never repeat a mutation blindly


class PosError(Exception):
    """A provider call failed. ``code`` and ``message`` are safe to log and to show."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int | None = None,
        execution: Execution = Execution.NOT_EXECUTED,
        retryable: bool = False,
        retry_after: float | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.execution = execution
        self.retryable = retryable
        self.retry_after = retry_after
        self.headers = headers or {}


class PosAuthError(PosError):
    """The provider rejected the credentials or the app lacks a permission (401 / 403)."""


class ReauthRequired(PosAuthError):
    """The connection has no usable credentials: the owner must authorize again."""

    def __init__(self, message: str = "The POS connection must be authorized again") -> None:
        super().__init__("REAUTH_REQUIRED", message)


# --- Catalog -------------------------------------------------------------------------------


@dataclass
class CatalogModifier:
    id: str
    name: str
    price_minor: int = 0
    available: bool = True


@dataclass
class CatalogModifierGroup:
    id: str
    name: str
    min_required: int = 0
    max_allowed: int | None = None
    modifiers: list[CatalogModifier] = field(default_factory=list)


@dataclass
class CatalogCategory:
    id: str
    name: str
    sort_order: int = 0


@dataclass
class CatalogItem:
    id: str
    name: str
    price_minor: int
    available: bool = True
    category_ids: list[str] = field(default_factory=list)
    modifier_group_ids: list[str] = field(default_factory=list)


@dataclass
class OrderType:
    id: str
    label: str
    is_default: bool = False
    is_hidden: bool = False
    # True = only the listed categories may be ordered with this type.
    filter_categories: bool = False
    category_ids: list[str] = field(default_factory=list)


@dataclass
class MenuSnapshot:
    """One complete read of a merchant's catalog. Only orderable items are in ``items``;
    everything left out, and why, is in ``issues``."""

    merchant_id: str
    merchant_name: str | None
    currency: str | None
    categories: list[CatalogCategory]
    items: list[CatalogItem]
    modifier_groups: list[CatalogModifierGroup]
    order_types: list[OrderType]
    issues: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MenuSnapshot:
        return cls(
            merchant_id=data["merchant_id"],
            merchant_name=data.get("merchant_name"),
            currency=data.get("currency"),
            categories=[CatalogCategory(**c) for c in data.get("categories", [])],
            items=[CatalogItem(**i) for i in data.get("items", [])],
            modifier_groups=[
                CatalogModifierGroup(**{**g, "modifiers": [CatalogModifier(**m) for m in g.get("modifiers", [])]})
                for g in data.get("modifier_groups", [])
            ],
            order_types=[OrderType(**t) for t in data.get("order_types", [])],
            issues=list(data.get("issues", [])),
        )

    def checksum(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True).encode()).hexdigest()


# --- Orders --------------------------------------------------------------------------------


@dataclass
class PosLine:
    """ONE unit of one item. Two of the same item are two lines, so each unit keeps its own
    modifiers and note."""

    item_id: str
    modifier_ids: list[str] = field(default_factory=list)
    note: str | None = None


@dataclass
class PosOrderRequest:
    """The confirmed order in the provider's ids. Built once, at confirmation, and stored."""

    order_type_id: str
    title: str  # the stable correlation marker: how a lost create response is found again
    note: str | None
    lines: list[PosLine]
    currency: str
    expected_total_minor: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PosOrderRequest:
        return cls(**{**data, "lines": [PosLine(**ln) for ln in data["lines"]]})

    def payload_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True).encode()).hexdigest()


@dataclass
class ProviderQuote:
    total_minor: int
    subtotal_minor: int | None  # None when the provider's answer does not let us derive it


@dataclass
class ExternalLine:
    id: str | None
    item_id: str | None
    printed: bool
    # None when the provider's answer did not include modifications for this line.
    modifier_ids: list[str] | None = None


@dataclass
class ExternalOrder:
    id: str
    total_minor: int | None
    currency: str | None
    state: str | None
    payment_state: str | None
    title: str | None
    lines: list[ExternalLine] | None  # None when line items were not part of the answer


@dataclass
class PrintRequest:
    id: str
    state: str | None
    order_id: str | None
    device_id: str | None


class PosProvider(Protocol):
    """What the fulfillment code needs from a POS. A provider lists what it supports in
    ``capabilities``; callers check before calling instead of catching NotImplementedError."""

    capabilities: frozenset[Capability]

    async def sync_menu(self, connection: Any) -> MenuSnapshot: ...

    async def quote(self, connection: Any, request: PosOrderRequest) -> ProviderQuote: ...

    async def create_order(self, connection: Any, request: PosOrderRequest) -> ExternalOrder: ...

    async def get_order(self, connection: Any, order_id: str) -> ExternalOrder | None: ...

    async def find_orders_by_title(self, connection: Any, title: str, since_ms: int) -> list[ExternalOrder]: ...

    async def request_print(self, connection: Any, order_id: str) -> PrintRequest: ...

    async def get_print_event(self, connection: Any, event_id: str) -> PrintRequest | None: ...
