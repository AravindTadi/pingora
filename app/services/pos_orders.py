"""Sending confirmed orders to the POS, printing them there, and reconciling the outcome.

The rules this module exists to keep:

* **One route per order.** When the customer confirms, the order either gets a
  ``pos_order_link`` (it goes to the POS) or standalone print jobs, never both, and the
  choice is not revisited if the configuration changes later.
* **Durable before remote.** The link and its CREATE operation are written in the order's
  own transaction. A worker marks the operation in flight and commits BEFORE it calls the
  POS, so a crash at any point leaves a record of what may have happened.
* **Never resend on doubt.** A create or print whose outcome is unknown (timeout, 5xx,
  unreadable answer, crash) is never sent again automatically. The order is looked up by
  its marker instead; a person decides when that does not settle it.
* **Facts only.** "created", "verified" and "printed" are what the POS reported when read
  back, not what a request's answer implied.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.session import get_sessionmaker, set_tenant
from app.integrations.pos import runtime
from app.integrations.pos.clover import orders as clover_orders
from app.integrations.pos.clover.service import CloverService
from app.integrations.pos.types import (
    Execution,
    ExternalOrder,
    PosAuthError,
    PosError,
    PosLine,
    PosOrderRequest,
    PrintRequest,
)
from app.logging_config import get_logger
from app.models import (
    Order,
    OrderStatus,
    OutboxEvent,
    PosConnection,
    PosConnectionStatus,
    PosCreateStatus,
    PosOperation,
    PosOperationStatus,
    PosOperationType,
    PosOrderLink,
    PosPrintStatus,
    PosProviderName,
    Restaurant,
)
from app.services import hours, pos_menu
from app.services.errors import Conflict, NotFoundError, ValidationFailed
from app.services.pos_connections import audit, pos_unavailable

if TYPE_CHECKING:
    from app.services.cart import CartQuote, PricedLine

log = get_logger(__name__)

LEASE = timedelta(seconds=120)
CREATE_MAX_ATTEMPTS = 6
PRINT_MAX_ATTEMPTS = 4
HOLD_RECHECK = timedelta(seconds=60)
# Delays between reconciliation reads: quick at first, then sparse. Never a tight poll.
RECONCILE_STEPS = (5, 15, 30, 60, 120, 300, 600, 900)
UNKNOWN_CREATE_GIVE_UP = len(RECONCILE_STEPS)
# Clover drops a print job that has not printed within an hour.
PRINT_DEADLINE = timedelta(hours=1)
MARKER_LOOKBACK = timedelta(minutes=10)

SYSTEM = "system"
_PENDING_PRINT = (PosPrintStatus.ACCEPTED, PosPrintStatus.PRINTING, PosPrintStatus.UNKNOWN_OUTCOME)
_PRINT_REASONS = ("PRINT_FAILED", "PRINT_UNCONFIRMED", "PARTIAL_PRINT", "PRINT_OUTCOME_UNKNOWN")


def _step(attempts: int) -> timedelta:
    return timedelta(seconds=RECONCILE_STEPS[min(attempts, len(RECONCILE_STEPS) - 1)])


# --- Routing and the cart ---------------------------------------------------------------------


async def route_for(session: AsyncSession, restaurant: Restaurant) -> PosConnection | None:
    """The POS connection new orders of this restaurant go to, or None for standalone.

    Three switches must all be on: the platform's (CLOVER_ENABLED, CLOVER_CREATE_ORDERS_ENABLED),
    the connection being active, and the owner's ``create_orders`` setting.
    """
    service = runtime.get_clover()  # None unless the platform switched Clover on
    if service is None or not service.settings.clover_create_orders_enabled:
        return None
    connection = await session.scalar(
        select(PosConnection).where(
            PosConnection.tenant_id == restaurant.tenant_id,
            PosConnection.restaurant_id == restaurant.id,
            PosConnection.provider == PosProviderName.CLOVER,
            PosConnection.environment == service.config.env,
            PosConnection.status == PosConnectionStatus.ACTIVE,
        )
    )
    if connection is None or not connection.order_type_id or not (connection.settings or {}).get("create_orders"):
        return None
    return connection


async def _pos_lines(
    session: AsyncSession, connection: PosConnection, lines: list[PricedLine]
) -> tuple[list[PosLine], list[str]]:
    """The cart in the POS's ids, one line per unit, and what cannot be mapped."""
    item_ids = await pos_menu.pos_ids(session, connection, "item", {ln.item.id for ln in lines})
    option_ids = await pos_menu.pos_ids(
        session, connection, "option", {o.option_id for ln in lines for o in ln.options}
    )
    out: list[PosLine] = []
    issues: list[str] = []
    for ln in lines:
        item_id = item_ids.get(ln.item.id)
        modifiers = [option_ids.get(o.option_id) for o in ln.options]
        if item_id is None or any(m is None for m in modifiers):
            # Never guess an id: an item the POS does not know cannot be ordered here.
            issues.append(f"Line {ln.line_id}: {ln.item.name} can't be ordered through chat right now")
            continue
        unit = PosLine(item_id=item_id, modifier_ids=[m for m in modifiers if m], note=ln.special_instructions)
        out.extend(PosLine(unit.item_id, list(unit.modifier_ids), unit.note) for _ in range(ln.quantity))
    return out, issues


async def apply_to_quote(session: AsyncSession, restaurant: Restaurant, quote: CartQuote) -> None:
    """For a restaurant whose orders go to the POS: check that every line maps to the POS
    and, when quoting is on, replace tax and total with the POS's own calculation.

    Fails closed: if the POS cannot price the cart the quote gets an issue and cannot be
    ordered. A price is never invented.
    """
    connection = await route_for(session, restaurant)
    if connection is None or not quote.lines:
        return
    lines, issues = await _pos_lines(session, connection, quote.lines)
    if issues:
        quote.issues.extend(issues)
        return
    service = runtime.get_clover()
    if quote.issues or service is None or not service.settings.clover_quote_enabled:
        return
    unavailable = "We can't confirm prices with the restaurant's system right now"
    assert connection.order_type_id is not None
    request = PosOrderRequest(
        order_type_id=connection.order_type_id,
        title="",
        note=None,
        lines=lines,
        currency=quote.currency,
        expected_total_minor=0,
    )
    try:
        priced = await service.quote(connection, request)
    except PosError as exc:
        log.warning("clover.quote_failed", code=exc.code, restaurant_id=str(restaurant.id))
        quote.issues.append(unavailable)
        return
    tax = priced.total_minor - quote.subtotal_minor - quote.fees_minor
    if (priced.subtotal_minor is not None and priced.subtotal_minor != quote.subtotal_minor) or tax < 0:
        # Our mirrored prices are behind Clover's: refresh the menu, and do not sell at either price.
        await _request_menu_sync(connection.id)
        quote.issues.append("Some prices just changed; please review the order again in a moment")
        return
    quote.tax_minor = tax
    quote.total_minor = priced.total_minor
    quote.tax_source = "pos"


async def _request_menu_sync(connection_id: uuid.UUID) -> None:
    # In its own short transaction: the caller's may be rolled back, and it must not hold
    # the connection row while it goes on to talk to the POS.
    async with get_sessionmaker()() as session:
        await session.execute(
            update(PosConnection)
            .where(PosConnection.id == connection_id)
            .values(menu_sync_requested_at=datetime.now(UTC))
        )
        await session.commit()


def _marker(order: Order) -> str:
    """Stable, not personal data, and readable on a ticket: ``PG12-9F3A1C2B``."""
    return f"PG{order.order_number}-{order.id.hex[:8].upper()}"


async def enqueue_order(
    session: AsyncSession, restaurant: Restaurant, order: Order, connection: PosConnection, quote: CartQuote
) -> PosOrderLink:
    """Pin the order to the POS route and queue its creation. Runs in the order's transaction."""
    lines, issues = await _pos_lines(session, connection, quote.lines)
    if issues or not lines or not connection.order_type_id:
        raise ValidationFailed(
            "The order cannot be sent to the restaurant's POS", code="POS_NOT_ORDERABLE", issues=issues
        )
    tz = hours.local_now(restaurant).tzinfo
    pickup = hours.format_time(order.pickup_eta.astimezone(tz)) if order.pickup_eta else "ASAP"
    # The least the kitchen needs: where it came from, when, and a pickup name. No phone number.
    parts = [f"WhatsApp pickup {pickup}", order.customer_name or "", order.notes or ""]
    request = PosOrderRequest(
        order_type_id=connection.order_type_id,
        title=_marker(order),
        note=clover_orders.clean_text(" | ".join(p for p in parts if p)),
        lines=lines,
        currency=order.currency,
        expected_total_minor=order.total_minor,
    )
    now = datetime.now(UTC)
    link = PosOrderLink(
        id=uuid.uuid4(),
        tenant_id=order.tenant_id,
        connection_id=connection.id,
        restaurant_id=order.restaurant_id,
        order_id=order.id,
        correlation_key=request.title,
        status=PosCreateStatus.QUEUED,
        print_status=PosPrintStatus.NOT_REQUESTED,
        request=request.to_dict(),
        payload_hash=request.payload_hash(),
        expected_total_minor=order.total_minor,
        currency=order.currency,
        reconcile_attempts=0,
    )
    session.add(link)
    await session.flush()
    session.add(
        PosOperation(
            tenant_id=order.tenant_id,
            connection_id=connection.id,
            order_link_id=link.id,
            operation_type=PosOperationType.CREATE_ORDER,
            dedupe_key=f"order:{order.id}",
            status=PosOperationStatus.QUEUED,
            attempt_count=0,
            next_attempt_at=now,
        )
    )
    audit(
        session,
        tenant_id=order.tenant_id,
        actor=SYSTEM,
        action="order_queued",
        connection_id=connection.id,
        order_id=order.id,
    )
    await session.flush()
    return link


# --- Staff actions ----------------------------------------------------------------------------


async def get_link(
    session: AsyncSession, restaurant: Restaurant, order_id: uuid.UUID, *, lock: bool = False
) -> PosOrderLink:
    query = select(PosOrderLink).where(
        PosOrderLink.tenant_id == restaurant.tenant_id,
        PosOrderLink.restaurant_id == restaurant.id,
        PosOrderLink.order_id == order_id,
    )
    link = await session.scalar(query.with_for_update() if lock else query)
    if link is None:
        raise NotFoundError("This order was not sent to a POS", code="ORDER_NOT_ON_POS")
    return link


async def status_view(session: AsyncSession, restaurant: Restaurant, order_id: uuid.UUID) -> dict[str, Any]:
    link = await get_link(session, restaurant, order_id)
    operations = list(
        await session.scalars(
            select(PosOperation)
            .where(PosOperation.tenant_id == restaurant.tenant_id, PosOperation.order_link_id == link.id)
            .order_by(PosOperation.created_at)
        )
    )
    return {
        "order_id": link.order_id,
        "provider": PosProviderName.CLOVER.value,
        "provider_order_id": link.provider_order_id,
        "marker": link.correlation_key,
        "status": link.status,
        "verified": link.verified_at is not None,
        "print_status": link.print_status,
        "action_required": link.action_required_reason,
        "expected_total_minor": link.expected_total_minor,
        "provider_total_minor": link.provider_total_minor,
        "provider_state": link.provider_state,
        # Reported by the POS. Pingora takes no payment and does not mark an order paid.
        "provider_payment_state": link.provider_payment_state,
        "print_requested_at": link.print_requested_at,
        "print_confirmed_at": link.print_confirmed_at,
        "last_reconciled_at": link.last_reconciled_at,
        "operations": [
            {
                "id": op.id,
                "type": op.operation_type,
                "kind": op.kind,
                "status": op.status,
                "attempts": op.attempt_count,
                "error_code": op.last_error_code,
                "created_at": op.created_at,
                "completed_at": op.completed_at,
            }
            for op in operations
        ],
    }


async def request_reconcile(
    session: AsyncSession, restaurant: Restaurant, order_id: uuid.UUID, *, actor: str
) -> PosOrderLink:
    """Ask for a fresh read of the order from the POS. Reads only: nothing is sent again."""
    link = await get_link(session, restaurant, order_id, lock=True)
    link.next_reconcile_at = datetime.now(UTC)
    link.reconcile_attempts = 0
    audit(
        session,
        tenant_id=link.tenant_id,
        actor=actor,
        action="reconcile_requested",
        connection_id=link.connection_id,
        order_id=order_id,
    )
    await session.flush()
    return link


async def request_reprint(
    session: AsyncSession, restaurant: Restaurant, order_id: uuid.UUID, *, actor: str, reason: str
) -> PosOperation:
    """A person asks for the ticket again. Always a new, audited operation; never automatic."""
    link = await get_link(session, restaurant, order_id, lock=True)
    if not link.provider_order_id:
        raise Conflict("The order is not in the POS yet", code="ORDER_NOT_ON_POS")
    busy = await session.scalar(
        select(PosOperation.id).where(
            PosOperation.tenant_id == link.tenant_id,
            PosOperation.order_link_id == link.id,
            PosOperation.operation_type == PosOperationType.PRINT,
            PosOperation.status.in_([PosOperationStatus.QUEUED, PosOperationStatus.IN_FLIGHT]),
        )
    )
    if busy is not None:
        raise Conflict("A print request for this order is already in progress", code="PRINT_IN_PROGRESS")
    operation = _print_operation(link, kind="manual", dedupe_key=f"manual:{uuid.uuid4()}", actor=actor, reason=reason)
    session.add(operation)
    link.print_status = PosPrintStatus.QUEUED
    audit(
        session,
        tenant_id=link.tenant_id,
        actor=actor,
        action="reprint_requested",
        connection_id=link.connection_id,
        order_id=order_id,
        reason=reason[:200],
    )
    await session.flush()
    return operation


async def resolve(
    session: AsyncSession,
    restaurant: Restaurant,
    order_id: uuid.UUID,
    service: CloverService,
    *,
    actor: str,
    resolution: str,
    reason: str,
    provider_order_id: str | None = None,
    confirm_not_in_pos: bool = False,
) -> PosOrderLink:
    """A privileged person settles an order the system could not: attach the POS order they
    found, send it again after confirming it is not in the POS, or close the matter."""
    link = await get_link(session, restaurant, order_id, lock=True)
    unsettled = link.status in (PosCreateStatus.UNKNOWN_OUTCOME, PosCreateStatus.FAILED) and not link.provider_order_id
    create_op = await session.scalar(
        select(PosOperation).where(
            PosOperation.tenant_id == link.tenant_id,
            PosOperation.order_link_id == link.id,
            PosOperation.operation_type == PosOperationType.CREATE_ORDER,
        )
    )
    now = datetime.now(UTC)
    if resolution == "attach":
        if not unsettled or not provider_order_id:
            raise Conflict("Only an order without a POS order can have one attached", code="NOT_RESOLVABLE")
        connection = await session.get(PosConnection, link.connection_id)
        assert connection is not None
        # Read through this restaurant's own connection: an id of another merchant is not found.
        try:
            found = await service.get_order(connection, provider_order_id)
        except PosError as exc:
            raise pos_unavailable(exc) from exc
        if found is None:
            raise NotFoundError("The POS has no such order for this merchant", code="PROVIDER_ORDER_NOT_FOUND")
        taken = await session.scalar(
            select(PosOrderLink.id).where(
                PosOrderLink.tenant_id == link.tenant_id,
                PosOrderLink.connection_id == link.connection_id,
                PosOrderLink.provider_order_id == found.id,
            )
        )
        if taken is not None:
            raise Conflict("That POS order already belongs to another order", code="PROVIDER_ORDER_TAKEN")
        link.provider_order_id = found.id
        link.status = PosCreateStatus.CREATED
        link.verified_at = None
        link.action_required_reason = None
        link.next_reconcile_at, link.reconcile_attempts = now, 0
        if create_op is not None:
            create_op.status, create_op.provider_id, create_op.completed_at = (
                PosOperationStatus.SUCCEEDED,
                found.id,
                now,
            )
    elif resolution == "requeue":
        if not unsettled or create_op is None:
            raise Conflict("Only an order without a POS order can be sent again", code="NOT_RESOLVABLE")
        if not confirm_not_in_pos:
            raise ValidationFailed(
                "Check the POS first, then set confirm_not_in_pos: sending again creates a second order if one exists",
                code="CONFIRMATION_REQUIRED",
            )
        link.status = PosCreateStatus.QUEUED
        link.action_required_reason = None
        link.next_reconcile_at = None
        create_op.status = PosOperationStatus.QUEUED
        create_op.attempt_count, create_op.next_attempt_at, create_op.completed_at = 0, now, None
        create_op.last_error_code = None
    elif resolution == "dismiss":
        link.action_required_reason = None
        link.next_reconcile_at = None
    else:
        raise ValidationFailed("resolution must be attach, requeue or dismiss")
    audit(
        session,
        tenant_id=link.tenant_id,
        actor=actor,
        action=f"resolved_{resolution}",
        connection_id=link.connection_id,
        order_id=order_id,
        reason=reason[:200],
    )
    await session.flush()
    return link


async def mark_order_changed(session: AsyncSession, connection: PosConnection, provider_order_id: str) -> bool:
    """A webhook said this POS order changed. If it is one of ours, read it again soon;
    anything else (in-store, delivery apps) is ignored."""
    touched = await session.scalars(
        update(PosOrderLink)
        .where(
            PosOrderLink.tenant_id == connection.tenant_id,
            PosOrderLink.connection_id == connection.id,
            PosOrderLink.provider_order_id == provider_order_id,
        )
        .values(next_reconcile_at=datetime.now(UTC), reconcile_attempts=0)
        .returning(PosOrderLink.id)
    )
    return touched.first() is not None


def _print_operation(
    link: PosOrderLink, *, kind: str, dedupe_key: str, actor: str = SYSTEM, reason: str | None = None
) -> PosOperation:
    return PosOperation(
        tenant_id=link.tenant_id,
        connection_id=link.connection_id,
        order_link_id=link.id,
        operation_type=PosOperationType.PRINT,
        kind=kind,
        dedupe_key=dedupe_key,
        status=PosOperationStatus.QUEUED,
        attempt_count=0,
        next_attempt_at=datetime.now(UTC),
        actor=actor,
        reason=reason,
    )


# --- The processor ----------------------------------------------------------------------------


class PosOrderProcessor:
    """Runs queued POS operations and reconciliations for one connection at a time."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        service: CloverService,
        settings: Settings,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessionmaker = sessionmaker
        self._service = service
        self._settings = settings
        self._now = clock

    @asynccontextmanager
    async def _session(self, connection: PosConnection) -> AsyncIterator[AsyncSession]:
        async with self._sessionmaker() as session:
            await set_tenant(session, connection.tenant_id)
            yield session

    async def run_connection(self, connection: PosConnection) -> int:
        done = await self._recover_interrupted(connection)
        for operation_id in await self._due_operations(connection):
            await self.run_operation(connection, operation_id)
            done += 1
        for link_id in await self._due_links(connection):
            await self.reconcile(connection, link_id)
            done += 1
        return done

    # --- Finding work ---------------------------------------------------------------------

    async def _recover_interrupted(self, connection: PosConnection) -> int:
        """An operation left in flight past its lease was interrupted (crash, restart) at a
        point where the POS may or may not have acted. It becomes an unknown outcome."""
        now = self._now()
        async with self._session(connection) as session:
            stuck = list(
                await session.scalars(
                    select(PosOperation)
                    .where(
                        PosOperation.tenant_id == connection.tenant_id,
                        PosOperation.connection_id == connection.id,
                        PosOperation.status == PosOperationStatus.IN_FLIGHT,
                        PosOperation.lease_expires_at < now,
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            for operation in stuck:
                link = await session.get(PosOrderLink, operation.order_link_id, with_for_update=True)
                assert link is not None
                self._unknown(operation, link, "INTERRUPTED", now)
                audit(
                    session,
                    tenant_id=link.tenant_id,
                    actor=SYSTEM,
                    action="operation_interrupted",
                    connection_id=connection.id,
                    order_id=link.order_id,
                    type=operation.operation_type,
                )
            await session.commit()
            return len(stuck)

    async def _due_operations(self, connection: PosConnection) -> list[uuid.UUID]:
        async with self._session(connection) as session:
            return list(
                await session.scalars(
                    select(PosOperation.id)
                    .where(
                        PosOperation.tenant_id == connection.tenant_id,
                        PosOperation.connection_id == connection.id,
                        PosOperation.status == PosOperationStatus.QUEUED,
                        PosOperation.next_attempt_at <= self._now(),
                    )
                    .order_by(PosOperation.created_at)
                    .limit(20)
                )
            )

    async def _due_links(self, connection: PosConnection) -> list[uuid.UUID]:
        async with self._session(connection) as session:
            return list(
                await session.scalars(
                    select(PosOrderLink.id)
                    .where(
                        PosOrderLink.tenant_id == connection.tenant_id,
                        PosOrderLink.connection_id == connection.id,
                        PosOrderLink.next_reconcile_at <= self._now(),
                    )
                    .order_by(PosOrderLink.next_reconcile_at)
                    .limit(20)
                )
            )

    def _hold(self, connection: PosConnection, operation: PosOperation) -> str | None:
        """Why nothing may be sent right now. A held operation waits; it is not failed."""
        if not self._settings.clover_enabled:
            return "CLOVER_DISABLED"
        if connection.status != PosConnectionStatus.ACTIVE:
            return "CONNECTION_NOT_ACTIVE"
        if operation.operation_type == PosOperationType.CREATE_ORDER:
            return None if self._settings.clover_create_orders_enabled else "CREATE_DISABLED"
        return None if self._settings.clover_print_enabled else "PRINT_DISABLED"

    # --- Running an operation -------------------------------------------------------------

    async def run_operation(self, connection: PosConnection, operation_id: uuid.UUID) -> None:
        now = self._now()
        async with self._session(connection) as session:
            operation = await session.scalar(
                select(PosOperation)
                .where(
                    PosOperation.tenant_id == connection.tenant_id,
                    PosOperation.id == operation_id,
                    PosOperation.status == PosOperationStatus.QUEUED,
                )
                .with_for_update(skip_locked=True)
            )
            if operation is None:
                return  # another worker has it, or it is no longer queued
            link = await session.get(PosOrderLink, operation.order_link_id, with_for_update=True)
            order = await session.get(Order, link.order_id) if link else None
            current = await session.scalar(
                select(PosConnection).where(PosConnection.id == connection.id).execution_options(populate_existing=True)
            )
            assert link is not None and order is not None and current is not None
            is_create = operation.operation_type == PosOperationType.CREATE_ORDER
            if is_create and order.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                # Cancelled while it certainly had not been sent: nothing goes to the POS.
                operation.status, operation.completed_at = PosOperationStatus.CANCELLED, now
                link.status = PosCreateStatus.CANCELLED
                await session.commit()
                return
            hold = self._hold(current, operation)
            if hold:
                operation.next_attempt_at, operation.last_error_code = now + HOLD_RECHECK, hold
                await session.commit()
                return
            # The durable "about to send" mark. Committed before the request leaves.
            operation.status = PosOperationStatus.IN_FLIGHT
            operation.attempt_count += 1
            operation.lease_expires_at = now + LEASE
            if is_create:
                link.status = PosCreateStatus.SENDING
            else:
                link.print_status = PosPrintStatus.REQUESTING
            request = PosOrderRequest.from_dict(link.request)
            provider_order_id, automatic = link.provider_order_id, operation.kind == "auto"
            await session.commit()

        if is_create:
            if self._settings.clover_quote_enabled:
                # Minutes may have passed since the customer confirmed. Ask Clover for its
                # total once more (a read: nothing is created) and send the order only if
                # it is still the amount the customer agreed to.
                try:
                    latest = await self._service.quote(current, request, fresh=True)
                except PosError as exc:
                    exc.execution = Execution.NOT_EXECUTED  # only a quote was asked for
                    await self._create_failed(current, operation_id, exc)
                    return
                if latest.total_minor != request.expected_total_minor:
                    changed = PosError("PRICE_CHANGED", "Clover's total no longer matches the confirmed order")
                    await self._create_failed(current, operation_id, changed)
                    return
            try:
                created = await self._service.create_order(current, request)
            except PosError as exc:
                await self._create_failed(current, operation_id, exc)
                return
            await self._create_succeeded(current, operation_id, created.id)
            return

        assert provider_order_id is not None
        try:
            # Read first (nothing is sent yet): a ticket Clover already printed is not fired again.
            existing = await self._service.get_order(current, provider_order_id)
        except PosError as exc:
            exc.execution = Execution.NOT_EXECUTED
            await self._print_failed(current, operation_id, exc)
            return
        printed = clover_orders.printed_summary(existing) if existing is not None else "none"
        if existing is None:
            await self._print_failed(current, operation_id, PosError("PROVIDER_ORDER_MISSING", "The POS order is gone"))
            return
        if automatic and printed != "none":
            await self._print_skipped(current, operation_id, printed)
            return
        try:
            event = await self._service.request_print(current, provider_order_id)
        except PosError as exc:
            await self._print_failed(current, operation_id, exc)
            return
        await self._print_accepted(current, operation_id, event)

    async def _load(self, session: AsyncSession, operation_id: uuid.UUID) -> tuple[PosOperation, PosOrderLink]:
        operation = await session.get(PosOperation, operation_id, with_for_update=True)
        assert operation is not None
        link = await session.get(PosOrderLink, operation.order_link_id, with_for_update=True)
        assert link is not None
        return operation, link

    @staticmethod
    def _unknown(
        operation: PosOperation, link: PosOrderLink, code: str, now: datetime, http_status: int | None = None
    ) -> None:
        operation.status = PosOperationStatus.UNKNOWN_OUTCOME
        operation.last_error_code, operation.last_http_status = code, http_status
        if operation.operation_type == PosOperationType.CREATE_ORDER:
            link.status = PosCreateStatus.UNKNOWN_OUTCOME
        else:
            link.print_status = PosPrintStatus.UNKNOWN_OUTCOME
            link.print_requested_at = link.print_requested_at or now
        link.next_reconcile_at = now + _step(0)
        link.reconcile_attempts = 0

    async def _alert(self, session: AsyncSession, link: PosOrderLink, reason: str) -> None:
        """Flag the order for a person and tell the restaurant's staff through the outbox."""
        link.action_required_reason = reason
        order = await session.get(Order, link.order_id)
        session.add(
            OutboxEvent(
                tenant_id=link.tenant_id,
                event_type="pos.action_required",
                aggregate_id=link.order_id,
                payload={
                    "order_id": str(link.order_id),
                    "restaurant_id": str(link.restaurant_id),
                    "order_number": order.order_number if order else None,
                    "reason": reason,
                },
            )
        )
        audit(
            session,
            tenant_id=link.tenant_id,
            actor=SYSTEM,
            action="action_required",
            connection_id=link.connection_id,
            order_id=link.order_id,
            reason=reason,
        )
        log.error("clover.action_required", order_id=str(link.order_id), reason=reason)

    async def _create_succeeded(
        self, connection: PosConnection, operation_id: uuid.UUID, provider_order_id: str
    ) -> None:
        now = self._now()
        async with self._session(connection) as session:
            operation, link = await self._load(session, operation_id)
            operation.status, operation.provider_id = PosOperationStatus.SUCCEEDED, provider_order_id
            operation.completed_at, operation.last_error_code = now, None
            link.provider_order_id = provider_order_id
            link.status = PosCreateStatus.CREATED
            link.action_required_reason = None
            link.next_reconcile_at, link.reconcile_attempts = now, 0
            audit(
                session,
                tenant_id=link.tenant_id,
                actor=SYSTEM,
                action="order_created",
                connection_id=connection.id,
                order_id=link.order_id,
            )
            link_id = link.id
            await session.commit()
        # Read it back at once: only a verified order may print.
        await self.reconcile(connection, link_id)

    async def _create_failed(self, connection: PosConnection, operation_id: uuid.UUID, exc: PosError) -> None:
        now = self._now()
        async with self._session(connection) as session:
            operation, link = await self._load(session, operation_id)
            operation.last_error_code, operation.last_http_status = exc.code, exc.http_status
            if exc.execution is Execution.UNKNOWN:
                # Timeout, 5xx, unreadable answer: the order may exist. Look for it; never resend.
                self._unknown(operation, link, exc.code, now, exc.http_status)
            elif isinstance(exc, PosAuthError):
                # Clover refused the credentials, so nothing was created. Wait for the owner.
                operation.status, operation.next_attempt_at = PosOperationStatus.QUEUED, now + timedelta(minutes=5)
                link.status = PosCreateStatus.QUEUED
                if link.action_required_reason != exc.code:
                    await self._alert(session, link, exc.code)
            elif exc.retryable and operation.attempt_count < CREATE_MAX_ATTEMPTS:
                # Throttled or never connected: definitely not created, so it is safe to queue again.
                delay = exc.retry_after if exc.retry_after is not None else min(5 * 2**operation.attempt_count, 300)
                operation.status, operation.next_attempt_at = PosOperationStatus.QUEUED, now + timedelta(seconds=delay)
                link.status = PosCreateStatus.QUEUED
            else:
                operation.status, operation.completed_at = PosOperationStatus.FAILED, now
                link.status = PosCreateStatus.FAILED
                await self._alert(session, link, exc.code)
            await session.commit()

    async def _print_accepted(self, connection: PosConnection, operation_id: uuid.UUID, event: PrintRequest) -> None:
        now = self._now()
        async with self._session(connection) as session:
            operation, link = await self._load(session, operation_id)
            operation.status, operation.provider_id = PosOperationStatus.SUCCEEDED, event.id
            operation.completed_at, operation.last_error_code = now, None
            link.print_status = PosPrintStatus.PRINTING if event.state == "PRINTING" else PosPrintStatus.ACCEPTED
            link.print_requested_at = now
            link.print_confirmed_at = None
            if link.action_required_reason in _PRINT_REASONS:
                link.action_required_reason = None
            link.next_reconcile_at, link.reconcile_attempts = now + _step(0), 0
            audit(
                session,
                tenant_id=link.tenant_id,
                actor=operation.actor or SYSTEM,
                action="print_requested",
                connection_id=connection.id,
                order_id=link.order_id,
                kind=operation.kind,
            )
            await session.commit()

    async def _print_skipped(self, connection: PosConnection, operation_id: uuid.UUID, printed: str) -> None:
        """Clover already printed some or all of the order before we asked."""
        now = self._now()
        async with self._session(connection) as session:
            operation, link = await self._load(session, operation_id)
            operation.completed_at = now
            if printed == "all":
                operation.status, operation.last_error_code = PosOperationStatus.SUCCEEDED, "ALREADY_PRINTED"
                link.print_status, link.print_confirmed_at = PosPrintStatus.CONFIRMED, now
            else:
                # Part of the ticket is out. Firing again could duplicate it: a person decides.
                operation.status, operation.last_error_code = PosOperationStatus.CANCELLED, "PARTIAL_PRINT"
                link.print_status = PosPrintStatus.UNKNOWN_OUTCOME
                await self._alert(session, link, "PARTIAL_PRINT")
            await session.commit()

    async def _print_failed(self, connection: PosConnection, operation_id: uuid.UUID, exc: PosError) -> None:
        now = self._now()
        async with self._session(connection) as session:
            operation, link = await self._load(session, operation_id)
            operation.last_error_code, operation.last_http_status = exc.code, exc.http_status
            if exc.execution is Execution.UNKNOWN:
                # The ticket may already be printing. Watch the printed flags; never fire again.
                self._unknown(operation, link, exc.code, now, exc.http_status)
            elif exc.retryable and operation.attempt_count < PRINT_MAX_ATTEMPTS:
                delay = exc.retry_after if exc.retry_after is not None else min(5 * 2**operation.attempt_count, 120)
                operation.status, operation.next_attempt_at = PosOperationStatus.QUEUED, now + timedelta(seconds=delay)
                link.print_status = PosPrintStatus.QUEUED
            else:
                operation.status, operation.completed_at = PosOperationStatus.FAILED, now
                link.print_status = PosPrintStatus.FAILED
                await self._alert(session, link, "PRINT_FAILED")
            await session.commit()

    # --- Reconciliation -------------------------------------------------------------------

    async def reconcile(self, connection: PosConnection, link_id: uuid.UUID) -> None:
        """Bring one order's record in line with what the POS holds. Reads only."""
        async with self._session(connection) as session:
            link = await session.get(PosOrderLink, link_id)
            if link is None:
                return
            status, provider_order_id = link.status, link.provider_order_id
            marker, created_at = link.correlation_key, link.created_at
            pending_print = link.print_status in _PENDING_PRINT
            # Modifiers only matter for the one-off verification of an order that has them.
            check_modifiers = link.verified_at is None and any(ln.get("modifier_ids") for ln in link.request["lines"])
            event_id = await session.scalar(
                select(PosOperation.provider_id)
                .where(
                    PosOperation.tenant_id == link.tenant_id,
                    PosOperation.order_link_id == link.id,
                    PosOperation.operation_type == PosOperationType.PRINT,
                    PosOperation.provider_id.is_not(None),
                )
                .order_by(PosOperation.created_at.desc())
                .limit(1)
            )

        recovered: str | None = None
        try:
            if status == PosCreateStatus.UNKNOWN_OUTCOME and not provider_order_id:
                since = int((created_at - MARKER_LOOKBACK).timestamp() * 1000)
                matches = await self._service.find_orders_by_title(connection, marker, since)
                if len(matches) != 1:
                    await self._create_still_unknown(connection, link_id, len(matches))
                    return
                recovered = provider_order_id = matches[0].id
            if not provider_order_id:
                await self._settle(connection, link_id, None, None, None)
                return
            order = await self._service.get_order(connection, provider_order_id, modifiers=check_modifiers)
            event = None
            if order is not None and pending_print and event_id and clover_orders.printed_summary(order) != "all":
                event = await self._service.get_print_event(connection, event_id)
        except PosError as exc:
            # A failed read changes nothing: try again later, a little further apart each time.
            log.warning("clover.reconcile_read_failed", code=exc.code, link_id=str(link_id))
            async with self._session(connection) as session:
                link = await session.get(PosOrderLink, link_id, with_for_update=True)
                if link is not None:
                    link.reconcile_attempts += 1
                    link.next_reconcile_at = self._now() + _step(link.reconcile_attempts)
                    await session.commit()
            return
        await self._settle(connection, link_id, recovered, order, event, read=True)

    async def _create_still_unknown(self, connection: PosConnection, link_id: uuid.UUID, matches: int) -> None:
        now = self._now()
        async with self._session(connection) as session:
            link = await session.get(PosOrderLink, link_id, with_for_update=True)
            if link is None or link.status != PosCreateStatus.UNKNOWN_OUTCOME or link.provider_order_id:
                return
            link.last_reconciled_at = now
            link.reconcile_attempts += 1
            if matches > 1:
                link.next_reconcile_at = None
                await self._alert(session, link, "MULTIPLE_PROVIDER_ORDERS")
            elif link.reconcile_attempts >= UNKNOWN_CREATE_GIVE_UP:
                # Not found is not proof it was never created. A person checks the POS.
                link.next_reconcile_at = None
                await self._alert(session, link, "CREATE_OUTCOME_UNKNOWN")
            else:
                link.next_reconcile_at = now + _step(link.reconcile_attempts)
            await session.commit()

    async def _settle(
        self,
        connection: PosConnection,
        link_id: uuid.UUID,
        recovered: str | None,
        order: ExternalOrder | None,
        event: PrintRequest | None,
        *,
        read: bool = False,
    ) -> None:
        now = self._now()
        async with self._session(connection) as session:
            link = await session.get(PosOrderLink, link_id, with_for_update=True)
            if link is None:
                return
            link.next_reconcile_at = None
            if not read:
                await session.commit()
                return
            link.last_reconciled_at = now
            if recovered and not link.provider_order_id and link.status == PosCreateStatus.UNKNOWN_OUTCOME:
                link.provider_order_id, link.status = recovered, PosCreateStatus.CREATED
                if link.action_required_reason == "CREATE_OUTCOME_UNKNOWN":
                    link.action_required_reason = None
                await session.execute(
                    update(PosOperation)
                    .where(
                        PosOperation.tenant_id == link.tenant_id,
                        PosOperation.order_link_id == link.id,
                        PosOperation.operation_type == PosOperationType.CREATE_ORDER,
                    )
                    .values(status=PosOperationStatus.SUCCEEDED, provider_id=recovered, completed_at=now)
                )
                audit(
                    session,
                    tenant_id=link.tenant_id,
                    actor=SYSTEM,
                    action="order_recovered",
                    connection_id=connection.id,
                    order_id=link.order_id,
                )
            if order is None:
                await self._alert(session, link, "PROVIDER_ORDER_MISSING")
                await session.commit()
                return
            link.provider_total_minor = order.total_minor
            link.provider_state = order.state
            link.provider_payment_state = order.payment_state

            if link.status == PosCreateStatus.CREATED and link.verified_at is None:
                problem = clover_orders.verify_order(PosOrderRequest.from_dict(link.request), order)
                if problem:
                    # What is in the POS is not what the customer confirmed: hold it, print nothing.
                    if link.action_required_reason != problem:
                        await self._alert(session, link, problem)
                else:
                    link.verified_at = now
                    link.action_required_reason = None
                    audit(
                        session,
                        tenant_id=link.tenant_id,
                        actor=SYSTEM,
                        action="order_verified",
                        connection_id=connection.id,
                        order_id=link.order_id,
                    )
                    if (
                        link.print_status == PosPrintStatus.NOT_REQUESTED
                        and self._settings.clover_print_enabled
                        and (connection.settings or {}).get("auto_print", True)
                    ):
                        # Exactly one automatic print per order: the unique key refuses a second.
                        session.add(_print_operation(link, kind="auto", dedupe_key=f"auto:{link.id}"))
                        link.print_status = PosPrintStatus.QUEUED

            if link.print_status in _PENDING_PRINT:
                printed = clover_orders.printed_summary(order)
                requested = link.print_requested_at or now
                if printed == "all":
                    # Clover's own line-item flags: the only evidence of a print it documents.
                    link.print_status, link.print_confirmed_at = PosPrintStatus.CONFIRMED, now
                    if link.action_required_reason in _PRINT_REASONS:
                        link.action_required_reason = None
                    audit(
                        session,
                        tenant_id=link.tenant_id,
                        actor=SYSTEM,
                        action="print_confirmed",
                        connection_id=connection.id,
                        order_id=link.order_id,
                    )
                elif event is not None and event.state == "FAILED":
                    link.print_status = PosPrintStatus.FAILED
                    await self._alert(session, link, "PRINT_FAILED")
                elif now - requested >= PRINT_DEADLINE:
                    # A print event that disappeared is not a success. Unconfirmed after the
                    # deadline means a person looks at the printer; nothing is fired again.
                    link.print_status = PosPrintStatus.EXPIRED_UNCONFIRMED
                    await self._alert(session, link, "PARTIAL_PRINT" if printed == "some" else "PRINT_UNCONFIRMED")
                else:
                    if event is not None and event.state == "PRINTING" and link.print_status == PosPrintStatus.ACCEPTED:
                        link.print_status = PosPrintStatus.PRINTING
                    link.reconcile_attempts += 1
                    link.next_reconcile_at = now + _step(link.reconcile_attempts)
            await session.commit()
