"""Customers, conversations and the message log."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Conversation,
    ConversationStatus,
    Customer,
    Message,
    MessageDirection,
    MessageRole,
)

# Delivery reports can arrive more than once and out of order, so a message's status only
# ever moves forward along this ranking. A late "sent" never overwrites "delivered".
_DELIVERY_RANK = {
    "accepted": 0,
    "scheduled": 0,
    "queued": 0,
    "sending": 1,
    "sent": 2,
    "failed": 3,
    "undelivered": 3,
    "canceled": 3,
    "delivered": 4,
    "read": 5,
}


# Conversation.state keys for the order summary awaiting the customer's confirmation: the
# fingerprint of the cart it showed, and when it was sent. Without the time it was never sent.
PENDING_KEY = "pending_confirmation"
PENDING_AT_KEY = "pending_confirmation_at"


async def mark_summary_sent(
    session: AsyncSession, conversation: Conversation, fingerprint: str, sent_at: datetime
) -> None:
    """Allow the customer to confirm the summary that has now been sent to them.

    Conditional on the fingerprint, in one statement: if another turn has replaced or
    cleared the pending summary while this one was being sent, nothing changes.
    """
    await session.flush()
    await session.execute(
        update(Conversation)
        .where(
            Conversation.tenant_id == conversation.tenant_id,
            Conversation.id == conversation.id,
            Conversation.state[PENDING_KEY].astext == fingerprint,
        )
        .values(state=Conversation.state.concat({PENDING_AT_KEY: sent_at.isoformat()}))
        .execution_options(synchronize_session=False)
    )
    await session.refresh(conversation, ["state"])


def normalize_phone(raw: str) -> str:
    """WhatsApp ids are digits with country code; store E.164 (+15125550123)."""
    digits = "".join(ch for ch in raw if ch.isdigit())
    return f"+{digits}"


async def upsert_customer(
    session: AsyncSession, tenant_id: uuid.UUID, *, wa_id: str, name: str | None = None
) -> Customer:
    """Find or create the customer for a WhatsApp sender.

    Atomic: several first messages from one new number can arrive at the same moment, so
    the insert lets the unique (tenant_id, phone_e164) constraint pick a winner instead of
    checking first. A concurrent loser waits for the winner's transaction, then reads its row.
    """
    phone = normalize_phone(wa_id)
    inserted = await session.scalar(
        pg_insert(Customer)
        .values(tenant_id=tenant_id, phone_e164=phone, wa_id=wa_id, name=name, notes={})
        .on_conflict_do_nothing(index_elements=[Customer.tenant_id, Customer.phone_e164])
        .returning(Customer.id)
    )
    customer = await session.scalar(
        select(Customer).where(Customer.tenant_id == tenant_id, Customer.phone_e164 == phone)
    )
    assert customer is not None
    if inserted is None:
        if name and not customer.name:
            customer.name = name
        if customer.wa_id != wa_id:
            customer.wa_id = wa_id
    return customer


async def get_or_open_conversation(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    restaurant_id: uuid.UUID,
    customer: Customer,
    channel: str,
    channel_account_id: uuid.UUID | None,
    idle_hours: int = 24,
    now: datetime | None = None,
) -> Conversation:
    now = now or datetime.now(UTC)
    # Nothing in the schema stops two active conversations for one customer, so serialise the
    # check-then-open per customer: concurrent messages then share a conversation. An advisory
    # lock rather than a lock on the customer row, because a worker turn updates the
    # conversation and then the customer, and this path would hold them in the opposite order.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"cust:{customer.id}"})
    conversation = await session.scalar(
        select(Conversation)
        .where(
            Conversation.tenant_id == tenant_id,
            Conversation.restaurant_id == restaurant_id,
            Conversation.customer_id == customer.id,
            Conversation.status == ConversationStatus.ACTIVE,
        )
        .order_by(Conversation.created_at.desc())
        .limit(1)
    )
    if (
        conversation
        and conversation.last_inbound_at
        and now - conversation.last_inbound_at > timedelta(hours=idle_hours)
    ):
        conversation.status = ConversationStatus.CLOSED
        conversation = None
    if conversation is None:
        conversation = Conversation(
            tenant_id=tenant_id,
            restaurant_id=restaurant_id,
            customer_id=customer.id,
            channel=channel,
            channel_account_id=channel_account_id,
            status=ConversationStatus.ACTIVE,
            state={},
        )
        session.add(conversation)
        await session.flush()
    elif channel_account_id is not None and conversation.channel_account_id != channel_account_id:
        # Replies go out from the number the customer wrote to most recently (it changes
        # when a restaurant moves to a new sender or provider).
        conversation.channel_account_id = channel_account_id
    return conversation


async def get_conversation(session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> Conversation:
    conversation = await session.scalar(
        select(Conversation).where(Conversation.tenant_id == tenant_id, Conversation.id == conversation_id)
    )
    if conversation is None:
        from app.services.errors import NotFoundError

        raise NotFoundError("Conversation not found")
    return conversation


def record_inbound(
    session: AsyncSession,
    conversation: Conversation,
    *,
    text: str,
    kind: str,
    channel_message_id: str | None,
    raw: dict[str, Any] | None = None,
) -> Message:
    message = Message(
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        role=MessageRole.USER,
        content={"text": text, "kind": kind, **({"raw": raw} if raw else {})},
        channel_message_id=channel_message_id,
    )
    session.add(message)
    conversation.last_inbound_at = datetime.now(UTC)
    return message


def record_outbound(
    session: AsyncSession,
    conversation: Conversation,
    *,
    text: str,
    role: MessageRole = MessageRole.ASSISTANT,
    buttons: list[dict[str, str]] | None = None,
    channel_message_id: str | None = None,
) -> Message:
    message = Message(
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        role=role,
        content={"text": text, **({"buttons": buttons} if buttons else {})},
        channel_message_id=channel_message_id,
        processed_at=datetime.now(UTC),
    )
    session.add(message)
    return message


async def record_delivery_status(
    session: AsyncSession, tenant_id: uuid.UUID, *, channel_message_id: str, status: str
) -> None:
    """Apply a provider delivery report to the outbound message it belongs to.

    Unknown statuses, repeats and reports older than what is stored change nothing.
    """
    status = status.lower()
    rank = _DELIVERY_RANK.get(status)
    if rank is None:
        return
    earlier = [name for name, value in _DELIVERY_RANK.items() if value < rank]
    await session.execute(
        update(Message)
        .where(
            Message.tenant_id == tenant_id,
            Message.channel_message_id == channel_message_id,
            Message.direction == MessageDirection.OUTBOUND,
            or_(Message.delivery_status.is_(None), Message.delivery_status.in_(earlier)),
        )
        .values(delivery_status=status)
    )


def record_llm_message(
    session: AsyncSession,
    conversation: Conversation,
    llm_message: dict[str, Any],
    *,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
) -> Message:
    role = MessageRole(llm_message["role"]) if llm_message["role"] in ("user", "assistant") else MessageRole.SYSTEM
    if role == MessageRole.USER and _is_tool_result(llm_message):
        role = MessageRole.TOOL
    message = Message(
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        direction=MessageDirection.INTERNAL,
        role=role,
        content={},
        llm_message=llm_message,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        processed_at=datetime.now(UTC),
    )
    session.add(message)
    return message


def _is_tool_result(llm_message: dict[str, Any]) -> bool:
    content = llm_message.get("content")
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


async def pending_inbound(session: AsyncSession, conversation: Conversation) -> list[Message]:
    rows = await session.scalars(
        select(Message)
        .where(
            Message.tenant_id == conversation.tenant_id,
            Message.conversation_id == conversation.id,
            Message.direction == MessageDirection.INBOUND,
            Message.processed_at.is_(None),
        )
        .order_by(Message.seq)
    )
    return list(rows)


async def llm_history(session: AsyncSession, conversation: Conversation, limit: int = 40) -> list[dict[str, Any]]:
    """The most recent LLM transcript, starting on a clean turn boundary.

    Entries are replayed exactly as stored (thinking blocks included). Trimming happens
    only at the front, at a user turn that is not a tool result, so tool_use/tool_result
    pairs are never split.
    """
    rows = list(
        await session.scalars(
            select(Message)
            .where(
                Message.tenant_id == conversation.tenant_id,
                Message.conversation_id == conversation.id,
                Message.direction == MessageDirection.INTERNAL,
                Message.llm_message.is_not(None),
            )
            .order_by(Message.seq.desc())
            .limit(limit)
        )
    )
    rows.reverse()
    messages = [r.llm_message for r in rows if r.llm_message]
    while messages and (messages[0]["role"] != "user" or _is_tool_result(messages[0])):
        messages.pop(0)
    return messages
