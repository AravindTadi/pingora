"""Domain errors. Each carries a stable machine code the AI layer can relay and explain."""

from __future__ import annotations

from typing import Any


class DomainError(Exception):
    code: str = "DOMAIN_ERROR"
    http_status: int = 400

    def __init__(self, message: str, *, code: str | None = None, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message, **self.details}


class NotFoundError(DomainError):
    code = "NOT_FOUND"
    http_status = 404


class ValidationFailed(DomainError):
    code = "VALIDATION_FAILED"
    http_status = 422


class ItemUnavailable(DomainError):
    code = "ITEM_UNAVAILABLE"
    http_status = 409


class Conflict(DomainError):
    code = "CONFLICT"
    http_status = 409


class RestaurantClosed(DomainError):
    code = "RESTAURANT_CLOSED"
    http_status = 409


class InvalidTransition(DomainError):
    code = "INVALID_TRANSITION"
    http_status = 409


class ConcurrencyConflict(DomainError):
    code = "VERSION_CONFLICT"
    http_status = 409


class ConfirmationRequired(DomainError):
    code = "CONFIRMATION_REQUIRED"
    http_status = 409
