"""Clover POS integration: the admin API, the OAuth redirect pages and the webhook.

Every route answers 404 while ``CLOVER_ENABLED`` is off. Nothing here ever returns a token,
a secret reference or the app secret.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy import select, update

from app.api.deps import (
    AdminDep,
    IntegrationsManage,
    IntegrationsRead,
    OrdersRead,
    OrdersWrite,
    PrincipalDep,
    PrintingOperate,
    SessionDep,
)
from app.db.session import set_tenant
from app.integrations.pos.clover import webhook
from app.integrations.pos.clover.service import CloverService
from app.logging_config import get_logger
from app.models import PosConnection, PosConnectionStatus, PosProviderName
from app.schemas.pos import (
    CloverSettingsUpdate,
    ConnectRequest,
    ConnectStarted,
    MenuLinkRequest,
    PosReprintRequest,
    PosResolveRequest,
)
from app.services import pos_connections, pos_menu, pos_orders
from app.services.pos_connections import OAuthFailure, actor_label

log = get_logger(__name__)

ATTEMPT_COOKIE = "pingora_clover_attempt"
_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def get_clover(request: Request) -> CloverService:
    service: CloverService | None = getattr(request.app.state, "clover", None)
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The Clover integration is not enabled")
    return service


CloverDep = Annotated[CloverService, Depends(get_clover)]

router = APIRouter(prefix="/v1/restaurants/{restaurant_id}", tags=["clover"])
public = APIRouter(prefix="/v1", tags=["clover"])


# --- Connection -------------------------------------------------------------------------------


@router.get("/integrations/clover")
async def clover_status(restaurant: IntegrationsRead, session: SessionDep, clover: CloverDep) -> dict[str, Any]:
    connection = await pos_connections.get_connection(session, restaurant)
    return pos_connections.status_view(connection, clover)


@router.post("/integrations/clover/connect", response_model=ConnectStarted)
async def clover_connect(
    restaurant: IntegrationsManage,
    session: SessionDep,
    clover: CloverDep,
    principal: PrincipalDep,
    body: ConnectRequest | None = None,
) -> ConnectStarted:
    """Start connecting the restaurant's Clover merchant. The owner opens ``authorize_url``
    in a browser and approves the app in their own Clover account."""
    token, attempt = await pos_connections.start_connect(
        session,
        restaurant,
        clover,
        actor=actor_label(principal),
        expected_merchant_id=body.expected_merchant_id if body else None,
        ttl_minutes=clover.settings.clover_oauth_attempt_ttl_minutes,
    )
    return ConnectStarted(authorize_url=clover.config.start_url(token), expires_at=attempt.expires_at)


@router.post("/integrations/clover/connect/sandbox-token")
async def clover_connect_sandbox_token(
    restaurant: IntegrationsManage, session: SessionDep, clover: CloverDep, principal: PrincipalDep, _: AdminDep
) -> dict[str, Any]:
    """Platform only, sandbox only: connect the test merchant with its test API token."""
    connection = await pos_connections.connect_sandbox_token(session, restaurant, clover, actor=actor_label(principal))
    return pos_connections.status_view(connection, clover)


@router.patch("/integrations/clover/settings")
async def clover_update_settings(
    body: CloverSettingsUpdate,
    restaurant: IntegrationsManage,
    session: SessionDep,
    clover: CloverDep,
    principal: PrincipalDep,
) -> dict[str, Any]:
    connection = await pos_connections.require_connection(session, restaurant)
    changes = body.model_dump(exclude_unset=True)
    mirror_before = bool((connection.settings or {}).get("menu_mirror"))
    await pos_connections.update_settings(session, connection, clover, changes, actor=actor_label(principal))
    if changes.get("menu_mirror") and not mirror_before:
        # Turning the mirror on shows the menu that was already read from Clover.
        await pos_menu.apply_active(session, restaurant, connection)
    return pos_connections.status_view(connection, clover)


@router.post("/integrations/clover/disconnect")
async def clover_disconnect(
    restaurant: IntegrationsManage, session: SessionDep, clover: CloverDep, principal: PrincipalDep
) -> dict[str, Any]:
    """Stop using the merchant and erase its tokens. Orders already in Clover stay there.
    To remove the app from the Clover account, the owner uninstalls it in Clover."""
    connection = await pos_connections.require_connection(session, restaurant)
    unresolved = await pos_connections.disconnect(session, connection, clover, actor=actor_label(principal))
    return {**pos_connections.status_view(connection, clover), "orders_needing_attention": unresolved}


# --- Menu -------------------------------------------------------------------------------------


@router.get("/integrations/clover/order-types")
async def clover_order_types(
    restaurant: IntegrationsRead, session: SessionDep, clover: CloverDep
) -> list[dict[str, Any]]:
    """The merchant's order types, read live, to choose the one chat orders are filed under."""
    connection = await pos_connections.require_connection(session, restaurant)
    return [
        {"id": t.id, "label": t.label, "is_default": t.is_default, "selected": t.id == connection.order_type_id}
        for t in await clover.list_order_types(connection)
        if not t.is_hidden
    ]


@router.post("/integrations/clover/sync")
async def clover_sync(restaurant: IntegrationsManage, session: SessionDep, clover: CloverDep) -> dict[str, Any]:
    """Read the catalog from Clover now. Read only: nothing is written to Clover."""
    connection = await pos_connections.require_connection(session, restaurant)
    return await pos_menu.run_sync(session, restaurant, connection, clover)


@router.get("/integrations/clover/menu")
async def clover_menu(restaurant: IntegrationsRead, session: SessionDep, clover: CloverDep) -> dict[str, Any]:
    connection = await pos_connections.require_connection(session, restaurant)
    return await pos_menu.menu_health(session, restaurant, connection)


@router.put("/integrations/clover/menu/links")
async def clover_link_item(
    body: MenuLinkRequest,
    restaurant: IntegrationsManage,
    session: SessionDep,
    clover: CloverDep,
    principal: PrincipalDep,
) -> dict[str, Any]:
    """Declare that an existing menu item is a given Clover item."""
    connection = await pos_connections.require_connection(session, restaurant)
    await pos_menu.link_item(
        session, restaurant, connection, menu_item_id=body.menu_item_id, pos_item_id=body.pos_item_id
    )
    pos_connections.audit(
        session,
        tenant_id=restaurant.tenant_id,
        actor=actor_label(principal),
        action="menu_item_linked",
        connection_id=connection.id,
        menu_item_id=str(body.menu_item_id),
        pos_item_id=body.pos_item_id,
    )
    if (connection.settings or {}).get("menu_mirror"):
        await pos_menu.apply_active(session, restaurant, connection)
    return await pos_menu.menu_health(session, restaurant, connection)


# --- Orders -----------------------------------------------------------------------------------


@router.get("/orders/{order_id}/pos")
async def order_pos_status(
    order_id: uuid.UUID, restaurant: OrdersRead, session: SessionDep, clover: CloverDep
) -> dict[str, Any]:
    return await pos_orders.status_view(session, restaurant, order_id)


@router.post("/orders/{order_id}/pos/reconcile")
async def order_pos_reconcile(
    order_id: uuid.UUID, restaurant: OrdersWrite, session: SessionDep, clover: CloverDep, principal: PrincipalDep
) -> dict[str, Any]:
    """Read the order from Clover again. Never sends anything a second time."""
    await pos_orders.request_reconcile(session, restaurant, order_id, actor=actor_label(principal))
    return await pos_orders.status_view(session, restaurant, order_id)


@router.post("/orders/{order_id}/pos/reprint")
async def order_pos_reprint(
    order_id: uuid.UUID,
    body: PosReprintRequest,
    restaurant: PrintingOperate,
    session: SessionDep,
    clover: CloverDep,
    principal: PrincipalDep,
) -> dict[str, Any]:
    """Ask Clover to print the order again. A new request, recorded with who asked and why."""
    await pos_orders.request_reprint(session, restaurant, order_id, actor=actor_label(principal), reason=body.reason)
    return await pos_orders.status_view(session, restaurant, order_id)


@router.post("/orders/{order_id}/pos/resolve")
async def order_pos_resolve(
    order_id: uuid.UUID,
    body: PosResolveRequest,
    restaurant: IntegrationsManage,
    session: SessionDep,
    clover: CloverDep,
    principal: PrincipalDep,
) -> dict[str, Any]:
    """Settle an order the system could not: attach the Clover order that was found, send
    it again after checking Clover, or dismiss the alert."""
    await pos_orders.resolve(
        session,
        restaurant,
        order_id,
        clover,
        actor=actor_label(principal),
        resolution=body.resolution,
        reason=body.reason,
        provider_order_id=body.provider_order_id,
        confirm_not_in_pos=body.confirm_not_in_pos,
    )
    return await pos_orders.status_view(session, restaurant, order_id)


# --- OAuth pages (opened by the owner's browser, no API key) ------------------------------------


def _finish(clover: CloverService, outcome: str, reason: str | None = None) -> Response:
    """Where the browser ends up: the admin UI when one is configured, else a short text."""
    target = clover.settings.clover_admin_return_url.strip()
    response: Response
    if target:
        parts = urlsplit(target)
        query = {"clover": outcome, **({"reason": reason} if reason else {})}
        joined = "&".join(q for q in (parts.query, urlencode(query)) if q)
        response = RedirectResponse(urlunsplit(parts._replace(query=joined)), status_code=status.HTTP_303_SEE_OTHER)
    elif outcome == "connected":
        response = PlainTextResponse("Clover is connected. You can close this page and finish the setup in Pingora.")
    elif outcome == "launch":
        response = PlainTextResponse(
            "To connect this Clover account, start from the Pingora admin: the connection is created there."
        )
    else:
        response = PlainTextResponse(
            f"Clover was not connected ({reason}). Start again from Pingora.", status_code=status.HTTP_400_BAD_REQUEST
        )
    response.headers.update(_NO_STORE)
    return response


@public.get("/integrations/clover/oauth/start", include_in_schema=False)
async def clover_oauth_start(clover: CloverDep, attempt: Annotated[str, Query(max_length=200)]) -> Response:
    """Bind the connect attempt to this browser, then hand over to Clover."""
    if not clover.config.oauth_configured or not await pos_connections.attempt_is_pending(attempt):
        return _finish(clover, "error", "invalid_attempt")
    state = pos_connections.attempt_state(attempt)
    response = RedirectResponse(clover.config.authorize_url(state), status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        ATTEMPT_COOKIE,
        attempt,
        max_age=clover.settings.clover_oauth_attempt_ttl_minutes * 60,
        path=clover.config.cookie_path,
        secure=clover.config.cookie_secure,
        httponly=True,
        samesite="lax",
    )
    response.headers.update(_NO_STORE)
    return response


@public.get("/integrations/clover/oauth/callback", include_in_schema=False)
async def clover_oauth_callback(
    request: Request,
    clover: CloverDep,
    code: Annotated[str | None, Query(max_length=500)] = None,
    merchant_id: Annotated[str | None, Query(max_length=100)] = None,
    client_id: Annotated[str | None, Query(max_length=100)] = None,
    state: Annotated[str | None, Query(max_length=200)] = None,
) -> Response:
    """Clover sends the owner's browser back here. The merchant in the query string is only
    a claim: it is attached to the restaurant the attempt was started for, and only after
    the code was exchanged on the server and the new token read that merchant."""
    try:
        await pos_connections.complete_oauth(
            clover,
            token=request.cookies.get(ATTEMPT_COOKIE),
            state=state,
            code=code,
            merchant_id=merchant_id,
            client_id=client_id,
        )
        response = _finish(clover, "connected")
    except OAuthFailure as exc:
        log.warning("clover.oauth_failed", reason=exc.reason)
        response = _finish(clover, "error", exc.reason)
    response.delete_cookie(ATTEMPT_COOKIE, path=clover.config.cookie_path)
    return response


@public.get("/integrations/clover/launch", include_in_schema=False)
async def clover_launch(clover: CloverDep) -> Response:
    """A merchant opened the app from inside Clover. Nothing is linked from here: whatever
    Clover put in the query string is ignored, and the owner connects from Pingora."""
    return _finish(clover, "launch")


# --- Webhook ----------------------------------------------------------------------------------


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > webhook.MAX_BODY_BYTES:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "Body too large")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > webhook.MAX_BODY_BYTES:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "Body too large")
        chunks.append(chunk)
    return b"".join(chunks)


@public.post("/webhooks/clover")
async def clover_webhook(request: Request, session: SessionDep, clover: CloverDep) -> dict[str, str]:
    """Clover says "something changed". The notification is authenticated, then only used
    to schedule a fresh read of the changed object: its content is never trusted."""
    try:
        body = json.loads(await _read_body(request))
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid JSON") from exc
    settings = clover.settings

    code = webhook.verification_code(body)
    if code is not None:
        # Clover's one-off check of the URL. It cannot carry the auth code (the code is
        # issued after this step), so it is only kept while setup mode is switched on.
        if settings.clover_webhook_setup_mode:
            request.app.state.clover_webhook_verification = {"code": code, "received_at": datetime.now(UTC)}
            log.info("clover.webhook_verification_received")
        return {"status": "ok"}

    expected = settings.clover_webhook_auth_code.get_secret_value()
    if not webhook.verify_auth(expected, request.headers.get(webhook.AUTH_HEADER)):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid webhook authentication")
    try:
        notification = webhook.parse_notification(body)
    except webhook.WebhookPayloadError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid notification") from exc
    if clover.config.client_id and notification.app_id != clover.config.client_id:
        log.warning("clover.webhook_other_app")
        return {"status": "ignored"}

    now = datetime.now(UTC)
    for merchant_id, events in notification.merchants.items():
        connection = await session.scalar(
            select(PosConnection).where(
                PosConnection.provider == PosProviderName.CLOVER,
                PosConnection.environment == clover.config.env,
                PosConnection.merchant_id == merchant_id,
                PosConnection.status != PosConnectionStatus.DISCONNECTED,
            )
        )
        if connection is None:
            continue  # a merchant nobody connected here (or one that disconnected)
        await set_tenant(session, connection.tenant_id)
        keys = {event.key for event in events}
        for order_id in {event.object_id for event in events if event.key in webhook.ORDER_KEYS}:
            await pos_orders.mark_order_changed(session, connection, order_id)
        flags: dict[str, datetime] = {}
        if keys & webhook.CATALOG_KEYS:
            flags["menu_sync_requested_at"] = now
        if keys & webhook.ACCOUNT_KEYS:
            flags["verify_requested_at"] = now
        if flags:
            await session.execute(update(PosConnection).where(PosConnection.id == connection.id).values(**flags))
        log.info("clover.webhook", connection_id=str(connection.id), events=len(events), keys=sorted(keys))
    return {"status": "ok"}


@public.get("/admin/integrations/clover/webhook-verification")
async def clover_webhook_verification(request: Request, clover: CloverDep, _: AdminDep) -> dict[str, Any]:
    """Setup only: the verification code Clover posted to the webhook URL, to paste into the
    Clover developer dashboard. Kept in memory, and only while CLOVER_WEBHOOK_SETUP_MODE is on."""
    if not clover.settings.clover_webhook_setup_mode:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "CLOVER_WEBHOOK_SETUP_MODE is off")
    received = getattr(request.app.state, "clover_webhook_verification", None)
    if received is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No verification request has arrived yet")
    return {"verification_code": received["code"], "received_at": received["received_at"]}
