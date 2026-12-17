"""Processes one queued inbound message: lock the conversation, run the AI turn, persist,
send the reply."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.orchestrator import FALLBACK_REPLY, Orchestrator, TurnInput, with_phone
from app.channels.types import ChannelSender, InboundJob, OutboundMessage
from app.db.session import set_tenant
from app.logging_config import get_logger
from app.models import ChannelAccount, Customer, MessageRole
from app.services import catalog, conversations

log = get_logger(__name__)


class InboundProcessor:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        orchestrator: Orchestrator,
        sender: ChannelSender,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._orchestrator = orchestrator
        self._sender = sender

    async def handle(self, job: InboundJob) -> None:
        async with self._sessionmaker() as session:
            await set_tenant(session, job.tenant_id)
            try:
                outbound, account, recipient, conversation, summary = await self._process(session, job)
            except Exception:
                await session.rollback()
                raise  # the queue retries; after the last attempt it calls on_dead_letter
            if outbound is None:
                await session.commit()
                return
            # Persist the turn before sending so a crash cannot lose the order; the outbound
            # row is updated with the provider message id afterwards.
            out_row = conversations.record_outbound(
                session,
                conversation,
                text=outbound.text,
                buttons=[{"id": b.id, "title": b.title} for b in outbound.buttons] or None,
            )
            await session.commit()

            result = await self._sender.send(account=account, recipient_id=recipient, message=outbound)
            out_row.channel_message_id = result.channel_message_id
            out_row.delivery_status = "sent" if result.ok else "failed"
            if summary and result.ok:
                # Only now can the customer confirm it. A send that failed or crashed leaves
                # the summary unconfirmable, and the next attempt to order shows it again.
                await conversations.mark_summary_sent(session, conversation, summary, datetime.now(UTC))
            await session.commit()

    async def _process(self, session: AsyncSession, job: InboundJob):  # type: ignore[no-untyped-def]
        # Serialize turns per conversation (SQS FIFO message groups do this in production).
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"conv:{job.conversation_id}"}
        )
        conversation = await conversations.get_conversation(session, job.tenant_id, job.conversation_id)
        pending = await conversations.pending_inbound(session, conversation)
        if not pending:
            return None, None, "", conversation, None  # already handled together with an earlier job

        # channel_account is outside row-level security and carries credentials, so the
        # tenant is checked here explicitly: a reply can only ever use its own tenant's sender.
        account = await session.scalar(
            select(ChannelAccount).where(
                ChannelAccount.tenant_id == job.tenant_id, ChannelAccount.id == conversation.channel_account_id
            )
        )
        customer = await session.scalar(
            select(Customer).where(Customer.tenant_id == job.tenant_id, Customer.id == conversation.customer_id)
        )
        assert account is not None and customer is not None
        # Replies leave from the number the customer wrote to, with that number's credentials.
        sender_account = account.sender_account()
        recipient = customer.wa_id or customer.phone_e164.lstrip("+")

        now = datetime.now(UTC)
        for message in pending:
            message.processed_at = now
        # Customers often send several short messages in a row; answer them as one turn.
        combined = "\n".join(m.content.get("text", "") for m in pending).strip()

        last_id = pending[-1].channel_message_id
        if last_id:
            await self._sender.mark_read(account=sender_account, channel_message_id=last_id)

        if conversation.ai_paused:
            log.info("worker.ai_paused", conversation_id=str(conversation.id))
            return None, sender_account, recipient, conversation, None

        restaurant = await catalog.get_restaurant(session, conversation.restaurant_id)
        result = await self._orchestrator.run_turn(
            session,
            TurnInput(restaurant=restaurant, conversation=conversation, customer=customer, inbound_text=combined),
        )
        log.info(
            "worker.turn_done",
            conversation_id=str(conversation.id),
            iterations=result.iterations,
            tokens_in=result.input_tokens,
            tokens_out=result.output_tokens,
            notes=result.notes,
            placed_order=result.effects.placed_order.order_number if result.effects.placed_order else None,
        )
        return result.outbound, sender_account, recipient, conversation, result.summary_fingerprint

    async def on_dead_letter(self, job: InboundJob) -> None:
        """All retries failed: tell the customer instead of leaving them on read."""
        try:
            async with self._sessionmaker() as session:
                await set_tenant(session, job.tenant_id)
                conversation = await conversations.get_conversation(session, job.tenant_id, job.conversation_id)
                account = await session.scalar(
                    select(ChannelAccount).where(
                        ChannelAccount.tenant_id == job.tenant_id,
                        ChannelAccount.id == conversation.channel_account_id,
                    )
                )
                customer = await session.scalar(select(Customer).where(Customer.id == conversation.customer_id))
                if account and customer:
                    restaurant = await catalog.get_restaurant(session, conversation.restaurant_id)
                    reply = with_phone(FALLBACK_REPLY, restaurant)
                    await self._sender.send(
                        account=account.sender_account(),
                        recipient_id=customer.wa_id or customer.phone_e164.lstrip("+"),
                        message=OutboundMessage(text=reply),
                    )
                    conversations.record_outbound(session, conversation, text=reply, role=MessageRole.SYSTEM)
                    await session.commit()
        except Exception:
            log.exception("worker.fallback_failed")
