"""Clover OAuth v2, high-trust (confidential server) flow with expiring tokens.

* authorize  GET  {authorize host}/oauth/v2/authorize?client_id=&redirect_uri=
* exchange   POST {api host}/oauth/v2/token     {client_id, client_secret, code}
* refresh    POST {api host}/oauth/v2/refresh   {client_id, refresh_token}
* recovery   POST {api host}/oauth/v2/recovery  {client_id, client_secret, recovery_token}

All four answer ``{access_token, access_token_expiration, refresh_token,
refresh_token_expiration}`` with expirations as Unix time in SECONDS (the rest of the
Platform API uses milliseconds). A refresh token works once. If our copy of the new pair
is lost, the refresh endpoint answers 401 with ``X-Clover-Recovery-Available: true`` and
the previous refresh token is accepted by the recovery endpoint for a limited time.

Docs: https://docs.clover.com/dev/docs/high-trust-app-auth-flow,
https://docs.clover.com/dev/docs/use-refresh-token-to-generate-new-expiring-token,
https://docs.clover.com/dev/docs/refresh-access-tokens
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.integrations.pos.clover.client import CloverClient
from app.integrations.pos.types import Execution, PosAuthError, PosError

# Anything above this is not a plausible Unix time in seconds (it is the year 5138): the
# value is in milliseconds, and treating it as seconds would make a token look eternal.
_MAX_EPOCH_SECONDS = 100_000_000_000


@dataclass(frozen=True)
class TokenSet:
    access_token: str = field(repr=False)
    access_expires_at: int | None  # Unix seconds; None = a token that does not expire
    refresh_token: str | None = field(repr=False, default=None)
    refresh_expires_at: int | None = None

    def to_secret(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "access_token_expiration": self.access_expires_at,
            "refresh_token": self.refresh_token,
            "refresh_token_expiration": self.refresh_expires_at,
        }

    @classmethod
    def from_secret(cls, secret: dict[str, Any]) -> TokenSet:
        return parse_token_response(secret, require_refresh=False)


def _epoch_seconds(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PosError("MALFORMED_TOKEN_RESPONSE", f"{name} is missing", execution=Execution.UNKNOWN)
    if value > _MAX_EPOCH_SECONDS:
        raise PosError("MALFORMED_TOKEN_RESPONSE", f"{name} is not in seconds", execution=Execution.UNKNOWN)
    return value


def parse_token_response(body: Any, *, require_refresh: bool = True) -> TokenSet:
    """Validate a token answer. An answer we cannot use is an UNKNOWN outcome: Clover may
    well have issued (and for a refresh, rotated) the pair."""
    if not isinstance(body, dict):
        raise PosError("MALFORMED_TOKEN_RESPONSE", "The token answer is not an object", execution=Execution.UNKNOWN)
    access = body.get("access_token")
    if not isinstance(access, str) or not access:
        raise PosError("MALFORMED_TOKEN_RESPONSE", "access_token is missing", execution=Execution.UNKNOWN)
    refresh = body.get("refresh_token")
    if refresh is None and not require_refresh:
        expires = body.get("access_token_expiration")
        return TokenSet(access, _epoch_seconds(expires, "access_token_expiration") if expires is not None else None)
    if not isinstance(refresh, str) or not refresh:
        raise PosError("MALFORMED_TOKEN_RESPONSE", "refresh_token is missing", execution=Execution.UNKNOWN)
    return TokenSet(
        access_token=access,
        access_expires_at=_epoch_seconds(body.get("access_token_expiration"), "access_token_expiration"),
        refresh_token=refresh,
        refresh_expires_at=_epoch_seconds(body.get("refresh_token_expiration"), "refresh_token_expiration"),
    )


class RecoveryAvailable(PosAuthError):
    """The refresh token was already used, but Clover will accept it as a recovery token."""


class CloverOAuth:
    def __init__(self, client: CloverClient) -> None:
        self._client = client
        self._config = client.config

    async def _post(self, path: str, operation: str, body: dict[str, str]) -> TokenSet:
        # Never repeated: an authorization code and a refresh token each work once.
        answer = await self._client.request("POST", path, operation=operation, safe=False, json=body)
        return parse_token_response(answer)

    async def exchange_code(self, code: str) -> TokenSet:
        try:
            return await self._post(
                "/oauth/v2/token",
                "oauth.token",
                {"client_id": self._config.client_id, "client_secret": self._config.client_secret, "code": code},
            )
        except PosError as exc:
            if exc.execution is Execution.NOT_EXECUTED and exc.http_status in (400, 401, 403, 404):
                raise PosAuthError("CODE_REJECTED", "Clover rejected the authorization code") from exc
            raise

    async def refresh(self, refresh_token: str) -> TokenSet:
        try:
            return await self._post(
                "/oauth/v2/refresh",
                "oauth.refresh",
                {"client_id": self._config.client_id, "refresh_token": refresh_token},
            )
        except PosError as exc:
            if exc.http_status == 401 and exc.headers.get("x-clover-recovery-available", "").lower() == "true":
                raise RecoveryAvailable("RECOVERY_AVAILABLE", "The refresh token was already used") from exc
            if exc.execution is Execution.NOT_EXECUTED and exc.http_status in (400, 401, 403):
                raise PosAuthError("REFRESH_REJECTED", "Clover rejected the refresh token") from exc
            raise

    async def recover(self, previous_refresh_token: str) -> TokenSet:
        try:
            return await self._post(
                "/oauth/v2/recovery",
                "oauth.recovery",
                {
                    "client_id": self._config.client_id,
                    "client_secret": self._config.client_secret,
                    "recovery_token": previous_refresh_token,
                },
            )
        except PosError as exc:
            if exc.execution is Execution.NOT_EXECUTED and exc.http_status in (400, 401, 403):
                raise PosAuthError("RECOVERY_REJECTED", "Clover rejected the recovery token") from exc
            raise
