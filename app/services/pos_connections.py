"""Connecting a restaurant to its Clover merchant, and managing that connection.

The owner authorizes in their own Clover account; Pingora never sees a Clover password.
A connect attempt is single use, expires after a few minutes, and is bound three ways: to
the restaurant it was started for, to the browser that started it (a cookie) and, when
Clover echoes it, to the ``state`` parameter. A merchant is never attached to a restaurant
because of a query string alone.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker, set_tenant
from app.integrations.pos.clover.service import CloverService
from app.integrations.pos.clover.tokens import SANDBOX_TOKEN_REF
from app.integrations.pos.types import PosError
from app.integrations.secrets import SecretStoreError
from app.logging_config import get_logger
from app.models import (
    PosAuditLog,
    PosConnection,
    PosConnectionStatus,
    PosCreateStatus,
    PosMenuLink,
    PosOAuthAttempt,
    PosOperation,
    PosOperationStatus,
    PosOrderLink,
    PosProviderName,
    Restaurant,
)
from app.services.access import Principal
from app.services.errors import Conflict, DomainError, NotFoundError, ValidationFailed

log = get_logger(__name__)

ATTEMPT_PREFIX = "cla"
MERCHANT_ID = re.compile(r"[A-Za-z0-9]{1,64}")
SETTING_FLAGS = ("menu_mirror", "create_orders", "auto_print")


class PosUnavailable(DomainError):
    """The POS could not be reached or refused the request."""

    code = "POS_UNAVAILABLE"
    http_status = 502


def pos_unavailable(exc: PosError) -> PosUnavailable:
    return PosUnavailable(exc.message, code=exc.code)


class OAuthFailure(Exception):
    """The callback could not connect the merchant. ``reason`` is a short public code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --- Small helpers ----------------------------------------------------------------------------


def actor_label(principal: Principal) -> str:
    return "platform" if principal.is_platform else f"api_key:{principal.key_id}"


def audit(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor: str,
    action: str,
    connection_id: uuid.UUID | None = None,
    order_id: uuid.UUID | None = None,
    **detail: Any,
) -> None:
    session.add(
        PosAuditLog(
            tenant_id=tenant_id,
            connection_id=connection_id,
            order_id=order_id,
            actor=actor,
            action=action,
            detail=detail,
        )
    )


def new_attempt_token(tenant_id: uuid.UUID) -> str:
    # The tenant id is not secret: it lets the lookup run inside that tenant's row-level
    # security, exactly like a tenant API key. The secret part is 256 random bits.
    return f"{ATTEMPT_PREFIX}_{tenant_id.hex}_{secrets.token_urlsafe(32)}"


def tenant_of_attempt(token: str) -> uuid.UUID | None:
    parts = token.split("_", 2)
    if len(parts) != 3 or parts[0] != ATTEMPT_PREFIX or len(parts[1]) != 32 or not parts[2]:
        return None
    try:
        return uuid.UUID(hex=parts[1])
    except ValueError:
        return None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def attempt_state(token: str) -> str:
    """The OAuth ``state`` for an attempt. Derived, so the value that travels through Clover
    and comes back in a URL is not the secret the browser's cookie holds."""
    return hashlib.sha256(b"clover-oauth-state:" + token.encode()).hexdigest()


async def get_connection(session: AsyncSession, restaurant: Restaurant) -> PosConnection | None:
    return await session.scalar(
        select(PosConnection).where(
            PosConnection.tenant_id == restaurant.tenant_id,
            PosConnection.restaurant_id == restaurant.id,
            PosConnection.provider == PosProviderName.CLOVER,
        )
    )


async def require_connection(session: AsyncSession, restaurant: Restaurant) -> PosConnection:
    connection = await get_connection(session, restaurant)
    if connection is None or connection.status == PosConnectionStatus.DISCONNECTED:
        raise NotFoundError("This restaurant is not connected to Clover", code="CLOVER_NOT_CONNECTED")
    return connection


def missing_setup(connection: PosConnection) -> list[str]:
    """What still stands between this connection and taking orders."""
    missing = []
    if connection.status in (PosConnectionStatus.REAUTH_REQUIRED, PosConnectionStatus.DISCONNECTED):
        missing.append("authorization")
    if not connection.order_type_id:
        missing.append("order_type")
    if connection.active_snapshot_version is None:
        missing.append("menu_sync")
    return missing


# --- Connecting -------------------------------------------------------------------------------


async def start_connect(
    session: AsyncSession,
    restaurant: Restaurant,
    service: CloverService,
    *,
    actor: str,
    expected_merchant_id: str | None = None,
    ttl_minutes: int = 10,
) -> tuple[str, PosOAuthAttempt]:
    """Create a connect attempt. Returns its token (shown once) and the stored attempt."""
    if not service.config.oauth_configured:
        raise Conflict(
            "Clover OAuth is not configured (CLOVER_CLIENT_ID, CLOVER_CLIENT_SECRET, CLOVER_REDIRECT_URI)",
            code="CLOVER_NOT_CONFIGURED",
        )
    if expected_merchant_id is not None and not MERCHANT_ID.fullmatch(expected_merchant_id):
        raise ValidationFailed("expected_merchant_id is not a Clover merchant id")
    existing = await get_connection(session, restaurant)
    if existing is not None and existing.status != PosConnectionStatus.DISCONNECTED:
        # Reconnecting never swaps in another merchant: disconnect first.
        if expected_merchant_id not in (None, existing.merchant_id):
            raise Conflict("Disconnect the current Clover merchant first", code="DIFFERENT_MERCHANT")
        expected_merchant_id = existing.merchant_id
    token = new_attempt_token(restaurant.tenant_id)
    attempt = PosOAuthAttempt(
        tenant_id=restaurant.tenant_id,
        restaurant_id=restaurant.id,
        environment=service.config.env,
        token_hash=_hash(token),
        expected_merchant_id=expected_merchant_id,
        actor=actor,
        expires_at=datetime.now(UTC) + timedelta(minutes=ttl_minutes),
    )
    session.add(attempt)
    audit(session, tenant_id=restaurant.tenant_id, actor=actor, action="connect_started")
    await session.flush()
    return token, attempt


async def attempt_is_pending(token: str) -> bool:
    """True while ``token`` names an unused, unexpired attempt. Changes nothing."""
    tenant_id = tenant_of_attempt(token)
    if tenant_id is None:
        return False
    async with get_sessionmaker()() as session:
        await set_tenant(session, tenant_id)
        attempt = await session.scalar(
            select(PosOAuthAttempt).where(
                PosOAuthAttempt.tenant_id == tenant_id, PosOAuthAttempt.token_hash == _hash(token)
            )
        )
        return attempt is not None and attempt.status == "pending" and attempt.expires_at > datetime.now(UTC)


async def complete_oauth(
    service: CloverService,
    *,
    token: str | None,
    state: str | None,
    code: str | None,
    merchant_id: str | None,
    client_id: str | None,
) -> PosConnection:
    """Finish the OAuth callback: redeem the attempt once, exchange the code on the server,
    check the merchant with the new token, then store the tokens and the connection."""
    tenant_id = tenant_of_attempt(token) if token else None
    if token is None or tenant_id is None:
        raise OAuthFailure("invalid_attempt")
    config = service.config

    async with get_sessionmaker()() as session:
        await set_tenant(session, tenant_id)
        attempt = await session.scalar(
            select(PosOAuthAttempt)
            .where(PosOAuthAttempt.tenant_id == tenant_id, PosOAuthAttempt.token_hash == _hash(token))
            .with_for_update()
        )
        if attempt is None:
            raise OAuthFailure("invalid_attempt")
        if attempt.status != "pending":
            raise OAuthFailure("attempt_used")  # a replayed callback
        now = datetime.now(UTC)
        problem: str | None = None
        if attempt.expires_at <= now:
            problem = "attempt_expired"
        elif attempt.environment != config.env:
            problem = "environment_mismatch"
        elif state is not None and not secrets.compare_digest(state.encode(), attempt_state(token).encode()):
            problem = "state_mismatch"
        elif not code:
            problem = "denied"  # the merchant cancelled, or Clover sent no code
        elif not merchant_id or not MERCHANT_ID.fullmatch(merchant_id):
            problem = "missing_merchant"
        elif client_id is not None and client_id != config.client_id:
            problem = "wrong_app"
        elif attempt.expected_merchant_id and attempt.expected_merchant_id != merchant_id:
            problem = "unexpected_merchant"
        # Used up from here on, whatever happens next: an authorization code is never
        # redeemed twice, and a second callback finds nothing to redeem it for.
        attempt.status = "failed" if problem else "consumed"
        attempt.consumed_at = now
        restaurant_id, actor = attempt.restaurant_id, attempt.actor
        await session.commit()
    if problem:
        raise OAuthFailure(problem)
    assert code is not None and merchant_id is not None

    try:
        tokens = await service.oauth.exchange_code(code)
    except PosError as exc:
        log.warning("clover.oauth_exchange_failed", code=exc.code)
        raise OAuthFailure("exchange_failed") from exc
    # The merchant id in the redirect is only a claim until the new token reads that merchant.
    try:
        merchant = await service.merchant_with_token(merchant_id, tokens.access_token)
    except PosError as exc:
        log.warning("clover.oauth_merchant_check_failed", code=exc.code)
        raise OAuthFailure("merchant_check_failed") from exc
    if merchant.get("id") != merchant_id:
        raise OAuthFailure("merchant_mismatch")

    async with get_sessionmaker()() as session:
        await set_tenant(session, tenant_id)
        restaurant = await session.scalar(
            select(Restaurant).where(Restaurant.tenant_id == tenant_id, Restaurant.id == restaurant_id)
        )
        if restaurant is None:
            raise OAuthFailure("invalid_attempt")
        try:
            connection = await _attach_merchant(
                session, restaurant, service, merchant_id=merchant_id, merchant_name=merchant.get("name"), actor=actor
            )
            await service.tokens.store(connection, tokens)
            audit(
                session,
                tenant_id=tenant_id,
                actor=actor,
                action="connected",
                connection_id=connection.id,
                environment=config.env,
            )
            await session.commit()
        except SecretStoreError as exc:
            log.error("clover.oauth_store_failed")
            raise OAuthFailure("credentials_store_failed") from exc
        except IntegrityError as exc:
            raise OAuthFailure("merchant_in_use") from exc
        return connection


async def _attach_merchant(
    session: AsyncSession,
    restaurant: Restaurant,
    service: CloverService,
    *,
    merchant_id: str,
    merchant_name: Any,
    actor: str,
) -> PosConnection:
    """Create or update the restaurant's connection row for a verified merchant."""
    env = service.config.env
    # pos_connection is outside row-level security, so this sees every tenant: a merchant
    # already connected anywhere else is refused.
    taken = await session.scalar(
        select(PosConnection.id).where(
            PosConnection.provider == PosProviderName.CLOVER,
            PosConnection.environment == env,
            PosConnection.merchant_id == merchant_id,
            PosConnection.status != PosConnectionStatus.DISCONNECTED,
            PosConnection.restaurant_id != restaurant.id,
        )
    )
    if taken is not None:
        raise OAuthFailure("merchant_in_use")
    connection = await session.scalar(
        select(PosConnection)
        .where(
            PosConnection.tenant_id == restaurant.tenant_id,
            PosConnection.restaurant_id == restaurant.id,
            PosConnection.provider == PosProviderName.CLOVER,
        )
        .with_for_update(key_share=True)
    )
    now = datetime.now(UTC)
    if connection is None:
        connection = PosConnection(
            id=uuid.uuid4(),
            tenant_id=restaurant.tenant_id,
            restaurant_id=restaurant.id,
            provider=PosProviderName.CLOVER,
            environment=env,
            merchant_id=merchant_id,
            settings={},
            token_version=0,
        )
        session.add(connection)
    elif connection.merchant_id != merchant_id or connection.environment != env:
        if connection.status != PosConnectionStatus.DISCONNECTED:
            raise OAuthFailure("different_merchant")
        # A different merchant after a disconnect starts from scratch: the old merchant's
        # ids, order type and menu mapping mean nothing here.
        await session.execute(
            delete(PosMenuLink).where(
                PosMenuLink.tenant_id == restaurant.tenant_id, PosMenuLink.connection_id == connection.id
            )
        )
        connection.merchant_id, connection.environment = merchant_id, env
        connection.order_type_id = connection.order_type_label = None
        connection.active_snapshot_version = None
        connection.menu_sync_status = "never"
        connection.settings = {}
    connection.merchant_name = merchant_name[:200] if isinstance(merchant_name, str) else connection.merchant_name
    connection.connected_at = now
    connection.disconnected_at = None
    connection.authorized_by = actor
    connection.last_error_code = None
    connection.menu_sync_requested_at = now  # the worker imports the menu in the background
    wants_active = bool((connection.settings or {}).get("active"))
    connection.status = PosConnectionStatus.PENDING_SETUP
    if wants_active and not missing_setup(connection):
        connection.status = PosConnectionStatus.ACTIVE  # a re-authorization of a working setup
    await session.flush()
    return connection


async def connect_sandbox_token(
    session: AsyncSession, restaurant: Restaurant, service: CloverService, *, actor: str
) -> PosConnection:
    """Sandbox only: connect the test merchant with its merchant-specific test token from
    the environment, for first smoke tests before OAuth is set up."""
    settings = service.settings
    merchant_id = settings.clover_sandbox_test_merchant_id.strip()
    token = settings.clover_sandbox_test_access_token.get_secret_value()
    if service.config.env != "sandbox" or settings.is_production:
        raise Conflict("The sandbox test token only works with CLOVER_ENV=sandbox", code="SANDBOX_ONLY")
    if not MERCHANT_ID.fullmatch(merchant_id) or not token:
        raise Conflict(
            "Set CLOVER_SANDBOX_TEST_MERCHANT_ID and CLOVER_SANDBOX_TEST_ACCESS_TOKEN", code="CLOVER_NOT_CONFIGURED"
        )
    try:
        merchant = await service.merchant_with_token(merchant_id, token)
    except PosError as exc:
        raise pos_unavailable(exc) from exc
    if merchant.get("id") != merchant_id:
        raise Conflict("The test token does not belong to the test merchant", code="MERCHANT_MISMATCH")
    try:
        connection = await _attach_merchant(
            session, restaurant, service, merchant_id=merchant_id, merchant_name=merchant.get("name"), actor=actor
        )
    except OAuthFailure as exc:
        raise Conflict("That Clover merchant is connected elsewhere", code=exc.reason.upper()) from exc
    connection.credentials_secret_ref = SANDBOX_TOKEN_REF
    connection.access_expires_at = connection.refresh_expires_at = None
    service.tokens.forget(connection.id)
    audit(
        session,
        tenant_id=restaurant.tenant_id,
        actor=actor,
        action="connected_sandbox_token",
        connection_id=connection.id,
    )
    await session.flush()
    return connection


# --- Settings, status and disconnect ----------------------------------------------------------


async def update_settings(
    session: AsyncSession,
    connection: PosConnection,
    service: CloverService,
    changes: dict[str, Any],
    *,
    actor: str,
) -> PosConnection:
    if "order_type_id" in changes and changes["order_type_id"] != connection.order_type_id:
        wanted = changes["order_type_id"]
        if wanted is None:
            if connection.status == PosConnectionStatus.ACTIVE and changes.get("active") is not False:
                raise Conflict("Deactivate the connection before removing its order type", code="CONNECTION_ACTIVE")
            connection.order_type_id = connection.order_type_label = None
        else:
            # Only an order type this merchant has right now is accepted, read live.
            try:
                order_types = await service.list_order_types(connection)
            except PosError as exc:
                raise pos_unavailable(exc) from exc
            match = next((t for t in order_types if t.id == wanted and not t.is_hidden), None)
            if match is None:
                raise ValidationFailed("That is not one of this merchant's order types", code="UNKNOWN_ORDER_TYPE")
            connection.order_type_id, connection.order_type_label = match.id, match.label[:200]
    flags = {key: bool(changes[key]) for key in SETTING_FLAGS if changes.get(key) is not None}
    if flags:
        connection.settings = {**(connection.settings or {}), **flags}
    if changes.get("active") is True:
        missing = missing_setup(connection)
        if missing:
            raise Conflict("The Clover setup is not complete", code="SETUP_INCOMPLETE", missing=missing)
        connection.status = PosConnectionStatus.ACTIVE
        connection.settings = {**(connection.settings or {}), "active": True}
    elif changes.get("active") is False:
        if connection.status == PosConnectionStatus.ACTIVE:
            connection.status = PosConnectionStatus.PENDING_SETUP
        connection.settings = {**(connection.settings or {}), "active": False}
    audit(
        session,
        tenant_id=connection.tenant_id,
        actor=actor,
        action="settings_changed",
        connection_id=connection.id,
        fields=sorted(k for k, v in changes.items() if v is not None or k == "order_type_id"),
    )
    await session.flush()
    return connection


async def disconnect(session: AsyncSession, connection: PosConnection, service: CloverService, *, actor: str) -> int:
    """Stop using the merchant. Nothing already in the POS is touched. Returns how many
    orders were left for a person to look at."""
    now = datetime.now(UTC)
    # Jobs that never left are cancelled; an order that may be in the POS is flagged, not guessed.
    await session.execute(
        update(PosOperation)
        .where(
            PosOperation.tenant_id == connection.tenant_id,
            PosOperation.connection_id == connection.id,
            PosOperation.status == PosOperationStatus.QUEUED,
        )
        .values(status=PosOperationStatus.CANCELLED, completed_at=now, last_error_code="CONNECTION_DISCONNECTED")
    )
    unresolved = list(
        await session.scalars(
            select(PosOrderLink).where(
                PosOrderLink.tenant_id == connection.tenant_id,
                PosOrderLink.connection_id == connection.id,
                PosOrderLink.status.in_(
                    [PosCreateStatus.QUEUED, PosCreateStatus.SENDING, PosCreateStatus.UNKNOWN_OUTCOME]
                ),
            )
        )
    )
    for link in unresolved:
        link.action_required_reason = "CONNECTION_DISCONNECTED"
        link.next_reconcile_at = None
    try:
        await service.tokens.erase(connection)
    except SecretStoreError:
        log.warning("clover.token_erase_failed", connection_id=str(connection.id))
    connection.credentials_secret_ref = None
    connection.access_expires_at = connection.refresh_expires_at = None
    connection.status = PosConnectionStatus.DISCONNECTED
    connection.disconnected_at = now
    connection.settings = {**(connection.settings or {}), "active": False}
    audit(
        session,
        tenant_id=connection.tenant_id,
        actor=actor,
        action="disconnected",
        connection_id=connection.id,
        unresolved_orders=len(unresolved),
    )
    await session.flush()
    return len(unresolved)


def status_view(connection: PosConnection | None, service: CloverService) -> dict[str, Any]:
    """What an admin may see: never a token, a secret reference or the app secret."""
    settings = service.settings
    flags = {
        "quote": settings.clover_quote_enabled,
        "create_orders": settings.clover_create_orders_enabled,
        "print": settings.clover_print_enabled,
    }
    if connection is None or connection.status == PosConnectionStatus.DISCONNECTED:
        return {
            "connected": False,
            "status": PosConnectionStatus.DISCONNECTED.value,
            "environment": service.config.env,
            "oauth_configured": service.config.oauth_configured,
            "platform_flags": flags,
        }
    options = connection.settings or {}
    return {
        "connected": True,
        "status": connection.status,
        "environment": connection.environment,
        "oauth_configured": service.config.oauth_configured,
        "merchant_id": connection.merchant_id,
        "merchant_name": connection.merchant_name,
        "order_type_id": connection.order_type_id,
        "order_type_label": connection.order_type_label,
        "settings": {key: bool(options.get(key, key == "auto_print")) for key in SETTING_FLAGS},
        "missing_setup": missing_setup(connection),
        "menu_sync_status": connection.menu_sync_status,
        "menu_version": connection.active_snapshot_version,
        "last_menu_sync_at": connection.last_menu_sync_at,
        "access_expires_at": connection.access_expires_at,
        "last_error_code": connection.last_error_code,
        "connected_at": connection.connected_at,
        "platform_flags": flags,
    }
