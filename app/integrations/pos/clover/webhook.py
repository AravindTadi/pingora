"""Clover webhook notifications: authentication and parsing. No I/O.

Clover does not sign its webhooks. Each notification carries the app's "Clover Auth Code"
in the ``X-Clover-Auth`` header, compared here in constant time. The body is

    {"appId": "...", "merchants": {"<merchant id>": [{"objectId": "O:<id>", "type": "UPDATE",
                                                       "ts": 1537970958000}, ...]}}

``objectId`` is ``<event key>:<object id>`` and ``ts`` is Unix time in milliseconds. A
notification says only that something changed: the handler never acts on its content, it
reads the current object from Clover. Docs: https://docs.clover.com/dev/docs/webhooks
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Any

AUTH_HEADER = "X-Clover-Auth"
MAX_BODY_BYTES = 256 * 1024
MAX_EVENTS = 2000

ORDER_KEYS = frozenset({"O"})
CATALOG_KEYS = frozenset({"I", "IC", "IG", "IM", "SH"})
ACCOUNT_KEYS = frozenset({"A", "M"})
KNOWN_KEYS = ORDER_KEYS | CATALOG_KEYS | ACCOUNT_KEYS | frozenset({"C", "CA", "E", "P"})
_TYPES = frozenset({"CREATE", "UPDATE", "DELETE"})
_ID = re.compile(r"[A-Za-z0-9]{1,64}")


class WebhookPayloadError(ValueError):
    """The body is not a Clover notification."""


@dataclass(frozen=True)
class WebhookEvent:
    key: str  # "O", "I", ...
    object_id: str
    type: str
    ts_ms: int


@dataclass(frozen=True)
class Notification:
    app_id: str
    merchants: dict[str, list[WebhookEvent]]


def verify_auth(expected: str, received: str | None) -> bool:
    """False while no auth code is configured: an empty secret authenticates nobody."""
    if not expected or not received:
        return False
    return secrets.compare_digest(expected.encode(), received.encode())


def verification_code(body: Any) -> str | None:
    """The code of Clover's one-off "verify this URL" request, or None for anything else."""
    if isinstance(body, dict) and set(body) == {"verificationCode"} and isinstance(body["verificationCode"], str):
        return body["verificationCode"][:200]
    return None


def parse_notification(body: Any) -> Notification:
    if not isinstance(body, dict):
        raise WebhookPayloadError("The body is not an object")
    app_id, merchants = body.get("appId"), body.get("merchants")
    if not isinstance(app_id, str) or not isinstance(merchants, dict):
        raise WebhookPayloadError("appId or merchants is missing")
    parsed: dict[str, list[WebhookEvent]] = {}
    count = 0
    for merchant_id, rows in merchants.items():
        if not isinstance(merchant_id, str) or not _ID.fullmatch(merchant_id) or not isinstance(rows, list):
            raise WebhookPayloadError("Invalid merchant entry")
        events: list[WebhookEvent] = []
        for row in rows:
            count += 1
            if count > MAX_EVENTS:
                raise WebhookPayloadError("Too many events")
            if not isinstance(row, dict):
                raise WebhookPayloadError("Invalid event")
            object_ref, kind, ts = row.get("objectId"), row.get("type"), row.get("ts")
            if not isinstance(object_ref, str) or kind not in _TYPES:
                raise WebhookPayloadError("Invalid event")
            if isinstance(ts, bool) or not isinstance(ts, int) or ts < 0:
                raise WebhookPayloadError("Invalid event timestamp")
            key, _, object_id = object_ref.partition(":")
            if key not in KNOWN_KEYS or not _ID.fullmatch(object_id):
                continue  # an event type this app does not know: ignored, not an error
            events.append(WebhookEvent(key=key, object_id=object_id, type=kind, ts_ms=ts))
        parsed[merchant_id] = events
    return Notification(app_id=app_id, merchants=parsed)
