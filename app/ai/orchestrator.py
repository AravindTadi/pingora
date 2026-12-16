"""The conversation engine: one bounded agent loop per customer turn.

build context -> call Claude with tools -> execute tool calls against the core -> feed
results back -> stop at a final answer or after N iterations -> guardrails -> render.

The transcript is append-only and persisted message by message, including thinking blocks,
so later turns replay exactly what the model saw.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import guardrails, safety
from app.ai.llm import LLMClient, LLMResponse, LLMUnavailable, safe_create
from app.ai.prompts import build_system_prompt, build_turn_context
from app.ai.safety import Moderator, build_moderator
from app.ai.tools import (
    CONFIRM_BUTTON_ID,
    EDIT_BUTTON_ID,
    ToolContext,
    TurnEffects,
    auto_review,
    execute_tool,
    tool_definitions,
)
from app.channels.types import Button, OutboundMessage
from app.config import Settings
from app.logging_config import get_logger
from app.models import Conversation, Customer, OrderStatus, Restaurant
from app.services import cart as cart_service
from app.services import catalog, conversations, orders
from app.services.hours import format_time, local_now
from app.services.order_state import CUSTOMER_STATUS_TEXT

log = get_logger(__name__)

FALLBACK_REPLY = "Sorry, I'm having trouble right now. Please try again in a minute, or call us if it's urgent."
PRICE_FALLBACK_REPLY = (
    "Sorry, let me double-check that so I don't give you a wrong price. Which item would you like me to look up?"
)
REFUSAL_REPLY = "Sorry, I can't help with that here. I can help you with our menu and your order."
MODERATION_REPLY = "Sorry, I can't respond to that. I'm happy to help with our menu or your order."
EMPTY_REPLY = "Sorry, could you say that again?"
HANDOFF_REPLY = "A team member will reply to you here."


_MARKERS = re.compile(r"\s*\[(?:button|list):[^\]]*\]")


def with_phone(text: str, restaurant: Restaurant) -> str:
    """Fallback replies point the customer at the restaurant's phone when there is one."""
    return f"{text} You can also call us at {restaurant.phone}." if restaurant.phone else text


@dataclass
class TurnInput:
    restaurant: Restaurant
    conversation: Conversation
    customer: Customer
    inbound_text: str
    now: datetime | None = None


@dataclass
class TurnResult:
    outbound: OutboundMessage | None
    effects: TurnEffects
    iterations: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def summary_fingerprint(self) -> str | None:
        """Set when ``outbound`` carries the order summary. The caller passes it to
        ``conversations.mark_summary_sent`` once the message has been sent."""
        quote = self.effects.review_quote
        return quote.fingerprint() if quote is not None and self.effects.placed_order is None else None


class Orchestrator:
    def __init__(self, llm: LLMClient, settings: Settings, moderator: Moderator | None = None) -> None:
        self.llm = llm
        self.settings = settings
        self.moderator = moderator or build_moderator(settings)
        self._tools = tool_definitions()

    async def run_turn(self, session: AsyncSession, turn: TurnInput) -> TurnResult:
        restaurant, conversation, customer = turn.restaurant, turn.conversation, turn.customer

        # Input safety runs before anything is sent to the model or written to the transcript.
        inbound_text = turn.inbound_text
        if self.settings.pii_masking_enabled:
            inbound_text, masked = safety.mask_pii(inbound_text)
            if masked:
                log.info("safety.pii_masked", kinds=masked)
        moderation = await self.moderator.check(inbound_text)
        if moderation.blocked:
            # The message never reaches the model and is not added to the model's history.
            log.warning("safety.blocked", categories=moderation.categories)
            blocked = TurnResult(outbound=OutboundMessage(text=MODERATION_REPLY), effects=TurnEffects())
            blocked.notes.append("moderation_blocked")
            return blocked
        if moderation.text:
            inbound_text = moderation.text

        menus = await catalog.get_menu_tree(session, restaurant)
        system = build_system_prompt(restaurant, menus)
        model = (restaurant.settings or {}).get("bedrock_model_id")  # per-tenant A/B override

        cart = await cart_service.get_cart(session, conversation)
        quote_before = await cart_service.quote(session, restaurant, cart) if cart else None
        latest_order = await orders.find_customer_order(session, conversation)
        context_text = build_turn_context(restaurant, customer, quote_before, latest_order, turn.now)

        history = await conversations.llm_history(session, conversation, self.settings.ai_history_messages)
        user_message = {
            "role": "user",
            "content": [
                {"type": "text", "text": context_text},
                {"type": "text", "text": safety.wrap_customer_text(inbound_text)},
            ],
        }
        conversations.record_llm_message(session, conversation, user_message)
        messages: list[dict[str, Any]] = [*history, user_message]

        ctx = ToolContext(
            session=session,
            restaurant=restaurant,
            conversation=conversation,
            customer=customer,
            inbound_text=turn.inbound_text,
            cart_ttl_hours=self.settings.cart_ttl_hours,
            confirmation_ttl_minutes=self.settings.order_confirmation_ttl_minutes,
            now=turn.now,
        )
        result = TurnResult(outbound=None, effects=ctx.effects)

        try:
            final = await self._loop(session, conversation, system, messages, ctx, result, model)
        except LLMUnavailable:
            result.notes.append("llm_unavailable")
            result.outbound = await self._reply_without_model(ctx, with_phone(FALLBACK_REPLY, restaurant))
            return result

        if final.stop_reason == "refusal":
            result.notes.append("refusal")
            result.outbound = await self._reply_without_model(ctx, REFUSAL_REPLY)
            return result

        reply = final.text
        # The engine, not the model, decides when the customer sees the order: any turn that
        # leaves a changed cart complete ends with the summary and the Confirm button.
        if await auto_review(ctx):
            result.notes.append("auto_review")
        quote_after = await ctx.quote() if ctx._cart is not None or cart is not None else None
        allowed = guardrails.allowed_amounts(menus, quote_after, ctx.effects.tool_results, context_text)
        bad = guardrails.ungrounded_amounts(reply, allowed)
        if bad and ctx.effects.review_quote is None:
            log.warning("guardrail.ungrounded_price", amounts=bad)
            result.notes.append("ungrounded_price")
            correction = {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"<{safety.SYSTEM_CHECK_TAG}>Your reply mentioned {', '.join(bad)}, which does "
                            "not match the menu, the cart or any tool result. Rewrite the reply using only "
                            f"prices from tool results, or leave prices out.</{safety.SYSTEM_CHECK_TAG}>"
                        ),
                    }
                ],
            }
            conversations.record_llm_message(session, conversation, correction)
            messages.append(correction)
            try:
                retry = await self._call(session, conversation, system, messages, result, model, allow_tools=False)
            except LLMUnavailable:
                retry = None
            if retry is None or guardrails.ungrounded_amounts(retry.text, allowed):
                result.outbound = await self._reply_without_model(ctx, PRICE_FALLBACK_REPLY)
                return result
            reply = retry.text

        if not reply:
            result.outbound = await self._reply_without_model(ctx, EMPTY_REPLY)
            return result
        result.outbound = self._render(restaurant, reply, ctx.effects)
        return result

    async def _reply_without_model(self, ctx: ToolContext, fallback: str) -> OutboundMessage:
        """The reply when the model gave none we can send.

        Tools may already have changed the order by then, and those changes are kept, so
        the engine reports them itself. ``fallback`` is sent only when nothing changed.
        """
        await auto_review(ctx)
        effects = ctx.effects
        notes = []
        if effects.cancelled_order is not None:
            number = effects.cancelled_order.order_number
            notes.append(CUSTOMER_STATUS_TEXT[OrderStatus.CANCELLED].format(number=number, reason=""))
        if effects.handoff_reason:
            notes.append(HANDOFF_REPLY)
        # _render adds the status of a placed order, and the summary with its buttons.
        if not notes and effects.placed_order is None and effects.review_quote is None:
            if not effects.cart_changed:
                return OutboundMessage(text=fallback)
            quote = await ctx.quote()
            lines = "; ".join(line.describe() for line in quote.lines)
            cart_now = f"Your cart now has: {lines}." if lines else "Your cart is empty."
            notes.append(f"{cart_now} What would you like to do next?")
        return self._render(ctx.restaurant, "\n\n".join(notes), effects)

    async def _call(
        self,
        session: AsyncSession,
        conversation: Conversation,
        system: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        result: TurnResult,
        model: str | None,
        *,
        allow_tools: bool = True,
    ) -> LLMResponse:
        response = await safe_create(
            self.llm, system=system, messages=messages, tools=self._tools, allow_tools=allow_tools, model=model
        )
        assistant = {"role": "assistant", "content": response.content}
        messages.append(assistant)
        conversations.record_llm_message(
            session, conversation, assistant, tokens_in=response.input_tokens, tokens_out=response.output_tokens
        )
        result.iterations += 1
        result.input_tokens += response.input_tokens
        result.output_tokens += response.output_tokens
        return response

    async def _loop(
        self,
        session: AsyncSession,
        conversation: Conversation,
        system: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        ctx: ToolContext,
        result: TurnResult,
        model: str | None,
    ) -> LLMResponse:
        max_iterations = self.settings.ai_max_tool_iterations
        for i in range(max_iterations):
            # On the last iteration tools are disabled so the model must answer in text and the
            # transcript never ends on an unanswered tool call.
            last = i == max_iterations - 1
            response = await self._call(session, conversation, system, messages, result, model, allow_tools=not last)
            if response.stop_reason != "tool_use" or not response.tool_uses:
                return response
            # Tools run sequentially: they share one database transaction.
            outcomes = [await execute_tool(ctx, tool_use) for tool_use in response.tool_uses]
            tool_message = {"role": "user", "content": [o.to_block() for o in outcomes]}
            messages.append(tool_message)
            conversations.record_llm_message(session, conversation, tool_message)
            log.info(
                "ai.tools",
                tools=[o.name for o in outcomes],
                errors=[o.result.get("error") for o in outcomes if o.is_error],
            )
        return response  # pragma: no cover - the last iteration never returns tool_use

    @staticmethod
    def _render(restaurant: Restaurant, reply: str, effects: TurnEffects) -> OutboundMessage:
        # Button markers are how taps arrive from the channel; the model must never emit them.
        reply = _MARKERS.sub("", reply).strip()
        if effects.placed_order is not None:
            order = effects.placed_order
            if f"#{order.order_number}" not in reply:
                eta = format_time(order.pickup_eta.astimezone(local_now(restaurant).tzinfo)) if order.pickup_eta else ""
                line = CUSTOMER_STATUS_TEXT[order.status].format(number=order.order_number, eta=eta, reason="")  # type: ignore[index]
                reply = f"{reply}\n\n{line}".strip()
            return OutboundMessage(text=reply)
        if effects.review_quote is not None:
            summary = effects.review_quote.summary_text(restaurant)
            text = f"{reply}\n\n{summary}" if reply else summary
            return OutboundMessage(
                text=text,
                buttons=[Button(CONFIRM_BUTTON_ID, "Confirm order"), Button(EDIT_BUTTON_ID, "Edit order")],
            )
        return OutboundMessage(text=reply or EMPTY_REPLY)
