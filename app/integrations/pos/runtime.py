"""The process-wide POS provider, set once when the application starts.

The cart and order services are plain functions called from many places (the AI tools,
the staff API, tests). They ask here for the provider instead of having it threaded
through every call. None means no POS is configured, and everything stays standalone.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.integrations.pos.clover.service import CloverService

_clover: CloverService | None = None


def set_clover(service: CloverService | None) -> None:
    global _clover
    _clover = service


def get_clover() -> CloverService | None:
    return _clover
