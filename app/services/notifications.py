"""Turns order domain events into customer and staff messages, and relays the outbox.

Customer status messages are templated text, not LLM output: they are frequent, must be
exact, and should cost nothing in tokens.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.channels.types import ChannelSender, OutboundMessage
from app.db.session import set_tenant
from app.logging_config import get_logger
from app.models import (
    ChannelAccount,
    Conversation,
    MessageRole,
    Order,
    OrderStatus,
    OutboxEvent,
    Restaurant,
    Tenant,
    TenantStatus,
)
from app.services import conversations, hours, orders
from app.services.money import format_money
from app.services.order_state import CUSTOMER_STATUS_TEXT

log = get_logger(__name__)

CUSTOMER_SERVICE_WINDOW = timedelta(hours=24)
# Statuses the customer hears about from the notification service. "placed" is answered
# in the chat turn itself; "preparing" is optional noise for pickup orders.
CUSTOMER_NOTIFY = {OrderStatus.CONFIRMED, OrderStatus.READY, OrderStatus.REJECTED, OrderStatus.CANCELLED}


class NotificationService:
    def __init__(self, sender: ChannelSender) -> None:
        self._wa = sender

    async def handle(self, session: AsyncSession, event: OutboxEvent) -> None:
        if event.event_type == "pos.action_required":
            await self._alert_pos_problem(session, event)
            return
        status = event.event_type.removeprefix("order.")
        order = await orders.get_order(session, event.tenant_id, event.aggregate_id)
        restaurant = await session.scalar(select(Restaurant).where(Restaurant.id == order.restaurant_id))
        assert restaurant is not None
        conversation = None
        if order.conversation_id:
            conversation = await session.scalar(
                select(Conversation).where(
                    Conversation.tenant_id == order.tenant_id, Conversation.id == order.conversation_id
                )
            )
        account = await self._channel_account(session, restaurant, conversation)
        if account is None:
            log.warning("notify.no_channel_account", restaurant_id=str(restaurant.id))
            return

        if status in (OrderStatus.PLACED, OrderStatus.CANCELLED):
            await self._alert_staff(restaurant, account, order, status)

        actor = event.payload.get("actor")
        if status in CUSTOMER_NOTIFY and not (status == OrderStatus.CANCELLED and actor in ("customer", "ai")):
            await self._notify_customer(session, restaurant, account, conversation, order, OrderStatus(status))

    async def _channel_account(
        self, session: AsyncSession, restaurant: Restaurant, conversation: Conversation | None
    ) -> ChannelAccount | None:
        if conversation and conversation.channel_account_id:
            # channel_account is outside row-level security: check the tenant explicitly.
            account = await session.scalar(
                select(ChannelAccount).where(
                    ChannelAccount.tenant_id == restaurant.tenant_id,
                    ChannelAccount.id == conversation.channel_account_id,
                )
            )
            if account:
                return account
        return await session.scalar(
            select(ChannelAccount)
            .where(
                ChannelAccount.tenant_id == restaurant.tenant_id,
                ChannelAccount.restaurant_id == restaurant.id,
                ChannelAccount.status == "active",
            )
            .order_by(ChannelAccount.created_at)
            .limit(1)
        )

    async def _notify_customer(
        self,
        session: AsyncSession,
        restaurant: Restaurant,
        account: ChannelAccount,
        conversation: Conversation | None,
        order: Order,
        status: OrderStatus,
    ) -> None:
        tz = hours.local_now(restaurant).tzinfo
        eta = hours.format_time(order.pickup_eta.astimezone(tz)) if order.pickup_eta else "soon"
        reason = f" ({order.status_reason})" if order.status_reason else ""
        text = CUSTOMER_STATUS_TEXT[status].format(number=order.order_number, eta=eta, reason=reason)
        recipient = order.customer.wa_id or order.customer.phone_e164.lstrip("+")

        in_window = bool(
            conversation
            and conversation.last_inbound_at
            and datetime.now(UTC) - conversation.last_inbound_at < CUSTOMER_SERVICE_WINDOW
        )
        if in_window:
            result = await self._wa.send(
                account=account.sender_account(), recipient_id=recipient, message=OutboundMessage(text=text)
            )
        else:
            # Outside the 24-hour window WhatsApp only allows pre-approved templates.
            templates: dict[str, Any] = (restaurant.settings or {}).get("whatsapp_templates", {})
            template = templates.get(f"order_{status.value}")
            if not template:
                log.warning("notify.outside_window_no_template", order=order.order_number, status=status.value)
                return
            result = await self._wa.send_template(
                account=account.sender_account(),
                recipient_id=recipient,
                template_name=template,
                language=templates.get("language", "en_US"),
                params=[str(order.order_number)],
            )
        if conversation is not None:
            row = conversations.record_outbound(session, conversation, text=text, role=MessageRole.SYSTEM)
            row.channel_message_id = result.channel_message_id
            row.delivery_status = "sent" if result.ok else "failed"

    async def _alert_pos_problem(self, session: AsyncSession, event: OutboxEvent) -> None:
        """An order sent to the POS needs a person: say so, with the code and nothing else."""
        order = await orders.get_order(session, event.tenant_id, event.aggregate_id)
        restaurant = await session.scalar(
            select(Restaurant).where(Restaurant.tenant_id == event.tenant_id, Restaurant.id == order.restaurant_id)
        )
        if restaurant is None:
            return
        numbers: list[str] = (restaurant.settings or {}).get("staff_alert_whatsapp", [])
        account = await self._channel_account(session, restaurant, None)
        if not numbers or account is None:
            log.warning("notify.pos_problem_unsent", reason=event.payload.get("reason"))
            return
        text = (
            f"CHECK ORDER #{order.order_number}: it may not have reached Clover or the kitchen "
            f"printer ({event.payload.get('reason')}). Look for it in Clover Orders and in the Pingora dashboard."
        )
        for number in numbers:
            await self._wa.send(
                account=account.sender_account(), recipient_id=number.lstrip("+"), message=OutboundMessage(text=text)
            )

    async def _alert_staff(self, restaurant: Restaurant, account: ChannelAccount, order: Order, status: str) -> None:
        numbers: list[str] = (restaurant.settings or {}).get("staff_alert_whatsapp", [])
        if not numbers:
            return
        if status == OrderStatus.PLACED:
            lines = [f"NEW ORDER #{order.order_number} - {format_money(order.total_minor, order.currency)}"]
            for item in order.items:
                opts = ", ".join(o["option"] for o in item.options_snapshot)
                lines.append(f"{item.quantity} x {item.name_snapshot}" + (f" ({opts})" if opts else ""))
                if item.special_instructions:
                    lines.append(f"   note: {item.special_instructions}")
            tz = hours.local_now(restaurant).tzinfo
            pickup = hours.format_time(order.pickup_eta.astimezone(tz)) if order.pickup_eta else "ASAP"
            lines.append(f"Pickup {pickup} for {order.customer_name or 'customer'}. Pay at counter.")
            lines.append("Accept it on the kitchen dashboard.")
        else:
            lines = [f"Order #{order.order_number} was cancelled by the customer."]
        for number in numbers:
            await self._wa.send(
                account=account.sender_account(),
                recipient_id=number.lstrip("+"),
                message=OutboundMessage(text="\n".join(lines)),
            )


class OutboxRelay:
    """Polls unpublished outbox events per tenant and hands them to the notification service.

    In production this publishes to EventBridge instead and the notification service
    consumes from there; the outbox table and its semantics stay the same.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        notifications: NotificationService,
        poll_interval: float = 2.0,
        max_attempts: int = 5,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._notifications = notifications
        self._interval = poll_interval
        self._max_attempts = max_attempts
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="outbox-relay")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _run(self) -> None:
        while True:
            try:
                await self.drain()
            except Exception:
                log.exception("outbox.drain_failed")
            await asyncio.sleep(self._interval)

    async def drain(self) -> int:
        async with self._sessionmaker() as session:
            tenant_ids = list(await session.scalars(select(Tenant.id).where(Tenant.status == TenantStatus.ACTIVE)))
        total = 0
        for tenant_id in tenant_ids:
            total += await self._drain_tenant(tenant_id)
        return total

    async def _drain_tenant(self, tenant_id: Any) -> int:
        processed = 0
        async with self._sessionmaker() as session:
            await set_tenant(session, tenant_id)
            events = list(
                await session.scalars(
                    select(OutboxEvent)
                    .where(
                        OutboxEvent.tenant_id == tenant_id,
                        OutboxEvent.published_at.is_(None),
                        OutboxEvent.attempts < self._max_attempts,
                    )
                    .order_by(OutboxEvent.created_at)
                    .limit(50)
                    .with_for_update(skip_locked=True)
                )
            )
            for event in events:
                try:
                    async with session.begin_nested():
                        await self._notifications.handle(session, event)
                    event.published_at = datetime.now(UTC)
                except Exception as exc:
                    log.exception("outbox.event_failed", event_type=event.event_type, event_id=str(event.id))
                    event.attempts += 1
                    event.last_error = str(exc)[:1000]
                processed += 1
            await session.commit()
        return processed
