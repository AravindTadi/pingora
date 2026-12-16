"""Staff API: kitchen order board, order detail, status transitions, and human handoff."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api.deps import ConversationsRead, ConversationsWrite, OrdersRead, OrdersWrite, SessionDep
from app.channels.types import OutboundMessage
from app.models import Actor, ChannelAccount, Conversation, Customer, Message, Order, OrderStatus
from app.schemas.order import (
    ConversationOut,
    MessageOut,
    OrderOut,
    OrderSummaryOut,
    StaffReply,
    TransitionRequest,
)
from app.services import conversations, orders
from app.services.errors import DomainError

router = APIRouter(prefix="/v1/restaurants/{restaurant_id}", tags=["orders"])


def _http(exc: DomainError) -> HTTPException:
    return HTTPException(exc.http_status, exc.to_dict())


@router.get("/orders", response_model=list[OrderSummaryOut])
async def list_orders(
    restaurant: OrdersRead,
    session: SessionDep,
    status_filter: Annotated[list[OrderStatus] | None, Query(alias="status")] = None,
    since: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[Order]:
    """Kitchen board and history. Example: ?status=placed&status=confirmed"""
    query = (
        select(Order)
        .where(Order.tenant_id == restaurant.tenant_id, Order.restaurant_id == restaurant.id)
        .order_by(Order.created_at.desc())
        .limit(limit)
    )
    if status_filter:
        query = query.where(Order.status.in_([s.value for s in status_filter]))
    if since:
        query = query.where(Order.created_at >= since)
    return list(await session.scalars(query))


@router.get("/orders/{order_id}", response_model=OrderOut)
async def get_order(order_id: uuid.UUID, restaurant: OrdersRead, session: SessionDep) -> Order:
    try:
        return await orders.get_order(session, restaurant.tenant_id, order_id, restaurant_id=restaurant.id)
    except DomainError as exc:
        raise _http(exc) from exc


@router.post("/orders/{order_id}/transitions", response_model=OrderOut)
async def transition_order(
    order_id: uuid.UUID, body: TransitionRequest, restaurant: OrdersWrite, session: SessionDep
) -> Order:
    """The single endpoint for Accept / Reject / Start / Ready / Picked up / Cancel."""
    try:
        order = await orders.get_order(session, restaurant.tenant_id, order_id, restaurant_id=restaurant.id)
        await orders.transition(
            session,
            order,
            body.to,
            actor=Actor.STAFF,
            reason=body.reason,
            eta_minutes=body.eta_minutes,
            expected_version=body.version,
        )
    except DomainError as exc:
        raise _http(exc) from exc
    return await orders.get_order(session, restaurant.tenant_id, order_id, restaurant_id=restaurant.id)


# --- Conversations & handoff --------------------------------------------------------------------


@router.get("/conversations", response_model=list[ConversationOut])
async def list_conversations(
    restaurant: ConversationsRead,
    session: SessionDep,
    needs_human: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[Conversation]:
    query = (
        select(Conversation)
        .where(Conversation.tenant_id == restaurant.tenant_id, Conversation.restaurant_id == restaurant.id)
        .order_by(Conversation.updated_at.desc())
        .limit(limit)
    )
    if needs_human is not None:
        query = query.where(Conversation.needs_human.is_(needs_human))
    return list(await session.scalars(query))


@router.get("/conversations/{conversation_id}/messages", response_model=list[MessageOut])
async def conversation_messages(
    conversation_id: uuid.UUID, restaurant: ConversationsRead, session: SessionDep
) -> list[Message]:
    """Full transcript including tool calls, for support and debugging."""
    conversation = await conversations.get_conversation(session, restaurant.tenant_id, conversation_id)
    return list(
        await session.scalars(select(Message).where(Message.conversation_id == conversation.id).order_by(Message.seq))
    )


@router.post("/conversations/{conversation_id}/messages", response_model=MessageOut, status_code=201)
async def staff_reply(
    conversation_id: uuid.UUID, body: StaffReply, request: Request, restaurant: ConversationsWrite, session: SessionDep
) -> Message:
    """Reply as a human. Pauses the AI for this conversation until resume-ai is called."""
    conversation = await session.scalar(
        select(Conversation)
        .options(selectinload(Conversation.customer))
        .where(Conversation.tenant_id == restaurant.tenant_id, Conversation.id == conversation_id)
    )
    if conversation is None or conversation.restaurant_id != restaurant.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    account = await session.scalar(
        select(ChannelAccount).where(
            ChannelAccount.tenant_id == restaurant.tenant_id, ChannelAccount.id == conversation.channel_account_id
        )
    )
    if account is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Conversation has no channel account")
    customer: Customer = conversation.customer
    conversation.ai_paused = True
    result = await request.app.state.channel_sender.send(
        account=account.sender_account(),
        recipient_id=customer.wa_id or customer.phone_e164.lstrip("+"),
        message=OutboundMessage(text=body.text),
    )
    from app.models import MessageRole

    row = conversations.record_outbound(
        session, conversation, text=body.text, role=MessageRole.STAFF, channel_message_id=result.channel_message_id
    )
    row.delivery_status = "sent" if result.ok else "failed"
    await session.flush()
    await session.refresh(row)
    return row


@router.post("/conversations/{conversation_id}/resume-ai", response_model=ConversationOut)
async def resume_ai(conversation_id: uuid.UUID, restaurant: ConversationsWrite, session: SessionDep) -> Conversation:
    conversation = await conversations.get_conversation(session, restaurant.tenant_id, conversation_id)
    conversation.ai_paused = False
    conversation.needs_human = False
    conversation.handoff_reason = None
    await session.flush()
    return conversation
