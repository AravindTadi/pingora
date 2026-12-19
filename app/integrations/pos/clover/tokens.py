"""Access tokens for a Clover connection: where they live and how they are rotated.

The token pair is kept in the secret store (AWS Secrets Manager), like every other
per-restaurant credential; ``pos_connection`` holds only the reference and the expiry
times. A refresh token works once, so rotation is single-flight: an in-process lock plus
a row lock on the connection, and the pair is read again under the lock so a second
worker uses what the first one stored instead of refreshing again.

If Clover rotates the pair and our write of it fails, the secret still holds the previous
refresh token. The next refresh is answered with "recovery available" and that same token
is then accepted by the recovery endpoint, so a lost answer does not force the owner to
authorize again.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.integrations.pos.clover.config import CloverConfig
from app.integrations.pos.clover.oauth import CloverOAuth, RecoveryAvailable, TokenSet
from app.integrations.pos.types import PosAuthError, PosError, ReauthRequired
from app.integrations.secrets import SecretStore, SecretStoreError
from app.logging_config import get_logger
from app.models import PosConnection, PosConnectionStatus

log = get_logger(__name__)

# Not a secret store reference: the sandbox test token from the environment. Sandbox only.
SANDBOX_TOKEN_REF = "settings:clover-sandbox-test-token"


def _utc(epoch_seconds: int | None) -> datetime | None:
    return datetime.fromtimestamp(epoch_seconds, UTC) if epoch_seconds is not None else None


class TokenManager:
    def __init__(
        self,
        settings: Settings,
        config: CloverConfig,
        oauth: CloverOAuth,
        secrets: SecretStore,
        sessionmaker: Callable[[], async_sessionmaker[AsyncSession]],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._config = config
        self._oauth = oauth
        self._secrets = secrets
        self._sessionmaker = sessionmaker
        self._clock = clock
        self._cache: dict[uuid.UUID, TokenSet] = {}
        self._locks: dict[uuid.UUID, asyncio.Lock] = {}

    def secret_name(self, connection: PosConnection) -> str:
        prefix = self._settings.secrets_name_prefix
        return f"{prefix}/tenants/{connection.tenant_id}/clover/{connection.environment}/{connection.merchant_id}"

    def _expiring(self, tokens: TokenSet) -> bool:
        if tokens.access_expires_at is None:
            return False
        return tokens.access_expires_at - self._clock() <= self._config.refresh_skew_seconds

    def forget(self, connection_id: uuid.UUID) -> None:
        self._cache.pop(connection_id, None)

    async def store(self, connection: PosConnection, tokens: TokenSet) -> None:
        """Save a new pair for ``connection`` and set its expiry columns. The caller commits."""
        connection.credentials_secret_ref = await self._secrets.put(self.secret_name(connection), tokens.to_secret())
        connection.access_expires_at = _utc(tokens.access_expires_at)
        connection.refresh_expires_at = _utc(tokens.refresh_expires_at)
        connection.token_version = (connection.token_version or 0) + 1
        self._cache[connection.id] = tokens

    async def erase(self, connection: PosConnection) -> None:
        """Overwrite the stored pair on disconnect (Clover documents no revoke endpoint)."""
        self.forget(connection.id)
        ref = connection.credentials_secret_ref
        if ref and ref != SANDBOX_TOKEN_REF:
            await self._secrets.put(self.secret_name(connection), {"disconnected": True})

    async def _load(self, connection: PosConnection) -> TokenSet:
        ref = connection.credentials_secret_ref
        if not ref:
            raise ReauthRequired("The connection has no stored credentials")
        if ref == SANDBOX_TOKEN_REF:
            token = self._settings.clover_sandbox_test_access_token.get_secret_value()
            if self._config.env != "sandbox" or not token:
                raise ReauthRequired("The sandbox test token is not configured")
            return TokenSet(access_token=token, access_expires_at=None)
        try:
            return TokenSet.from_secret(await self._secrets.get(ref))
        except SecretStoreError as exc:
            # The store is down or the secret is gone: not proof the tokens are bad.
            raise PosError(
                "CREDENTIALS_UNAVAILABLE", "The stored credentials could not be read", retryable=True
            ) from exc
        except PosError as exc:
            raise ReauthRequired("The stored credentials are not usable") from exc

    async def access_token(self, connection_id: uuid.UUID, *, rejected: str | None = None) -> str:
        """A valid access token for the connection, refreshing it when it is about to expire.

        ``rejected`` is a token Clover just answered 401 to: it is replaced unless another
        worker already did. Raises ``ReauthRequired`` when only the owner can fix it.
        """
        lock = self._locks.setdefault(connection_id, asyncio.Lock())
        async with lock:
            cached = self._cache.get(connection_id)
            if cached is not None and cached.access_token != rejected and not self._expiring(cached):
                return cached.access_token
            async with self._sessionmaker()() as session:
                # The row lock is what stops a second process from using the same refresh token.
                connection = await session.scalar(
                    select(PosConnection).where(PosConnection.id == connection_id).with_for_update(key_share=True)
                )
                if connection is None or connection.status in (
                    PosConnectionStatus.DISCONNECTED,
                    PosConnectionStatus.REAUTH_REQUIRED,
                ):
                    self.forget(connection_id)
                    raise ReauthRequired()
                if connection.environment != self._config.env:
                    raise PosError("ENVIRONMENT_MISMATCH", "The connection belongs to another Clover environment")
                tokens = await self._load(connection)
                if tokens.access_token != rejected and not self._expiring(tokens):
                    self._cache[connection_id] = tokens  # someone else refreshed it meanwhile
                    return tokens.access_token
                if tokens.refresh_token is None:
                    await self._require_reauth(session, connection, "TOKEN_REJECTED")
                    raise ReauthRequired("The access token was rejected and cannot be refreshed")
                try:
                    fresh = await self._rotate(tokens.refresh_token)
                except PosAuthError as exc:
                    await self._require_reauth(session, connection, exc.code)
                    raise ReauthRequired() from exc
                # If this write fails the old refresh token stays stored and becomes the
                # recovery token on the next attempt.
                try:
                    await self.store(connection, fresh)
                except SecretStoreError as exc:
                    self.forget(connection_id)
                    log.error("clover.token_store_failed", connection_id=str(connection_id))
                    raise PosError("CREDENTIALS_UNAVAILABLE", "The new credentials could not be stored") from exc
                connection.last_error_code = None
                await session.commit()
                log.info("clover.token_refreshed", connection_id=str(connection_id), version=connection.token_version)
                return fresh.access_token

    async def _rotate(self, refresh_token: str) -> TokenSet:
        try:
            return await self._oauth.refresh(refresh_token)
        except RecoveryAvailable:
            log.warning("clover.token_recovery")
            return await self._oauth.recover(refresh_token)

    async def _require_reauth(self, session: AsyncSession, connection: PosConnection, code: str) -> None:
        connection.status = PosConnectionStatus.REAUTH_REQUIRED
        connection.last_error_code = code
        await session.commit()
        self.forget(connection.id)
        log.error("clover.reauth_required", connection_id=str(connection.id), code=code)
