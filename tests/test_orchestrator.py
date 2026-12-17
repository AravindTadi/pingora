"""The AI loop with a scripted model: tool execution, the confirmation gate and guardrails."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.fake_llm import ScriptedLLM, text_response, tool_call, tool_calls
from app.ai.orchestrator import PRICE_FALLBACK_REPLY, Orchestrator, TurnInput
from app.ai.tools import tool_definitions
from app.config import get_settings
from app.models import Conversation, Customer, Message, Order, Restaurant
from app.services import conversations
from tests.conftest import OPEN_NOW


def _turn(restaurant: Restaurant, conversation: Conversation, customer: Customer, text: str) -> TurnInput:
    return TurnInput(
        restaurant=restaurant, conversation=conversation, customer=customer, inbound_text=text, now=OPEN_NOW
    )


def test_tool_definitions_are_valid_json_schema() -> None:
    defs = tool_definitions()
    assert {d["name"] for d in defs} >= {
        "get_restaurant_info",
        "get_menu",
        "search_menu",
        "get_item_details",
        "add_to_cart",
        "update_cart_item",
        "remove_from_cart",
        "clear_cart",
        "set_pickup_details",
        "review_order",
        "place_order",
        "get_order_status",
        "cancel_order",
        "handoff_to_staff",
    }
    for d in defs:
        assert d["input_schema"]["type"] == "object"


async def test_full_order_flow(
    session: AsyncSession, restaurant: Restaurant, conversation: Conversation, customer: Customer
) -> None:
    llm = ScriptedLLM()
    orch = Orchestrator(llm, get_settings())

    # Turn 1: customer orders; the model adds items, sets pickup, and asks for review.
    llm.queue(
        tool_calls(
            ("add_to_cart", {"item": "B01", "quantity": 1, "options": ["Medium", "Fries"]}),
            ("add_to_cart", {"item": "R01", "options": ["Dr Pepper"]}),
        ),
        tool_call("set_pickup_details", {"pickup_time": "7:15 pm", "customer_name": "Jordan"}),
        tool_call("review_order"),
        text_response("Here's your order, does this look right?"),
    )
    result = await orch.run_turn(
        session,
        _turn(restaurant, conversation, customer, "cheeseburger medium and a dr pepper, pickup 7:15, name Jordan"),
    )
    assert result.outbound is not None
    assert [b.id for b in result.outbound.buttons] == ["confirm_order", "edit_order"]
    assert "Total: $18.92" in result.outbound.text  # (14.49 + 2.99) + 8.25% tax
    first_request = llm.requests[0]
    assert first_request["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "<context>" in first_request["messages"][-1]["content"][0]["text"]
    assert result.summary_fingerprint is not None
    await conversations.mark_summary_sent(session, conversation, result.summary_fingerprint, OPEN_NOW)

    # Turn 2: customer taps Confirm; place_order passes the gate.
    llm.queue(tool_call("place_order"), text_response("You're all set!"))
    result = await orch.run_turn(
        session, _turn(restaurant, conversation, customer, "[button:confirm_order] Confirm order")
    )
    order = result.effects.placed_order
    assert order is not None
    assert f"#{order.order_number}" in result.outbound.text  # type: ignore[union-attr]
    stored = await session.scalar(select(Order).where(Order.id == order.id))
    assert stored is not None and stored.total_minor == order.total_minor

    # History is replayed on the next turn, starting at a user turn.
    llm.queue(text_response("Anything else?"))
    await orch.run_turn(session, _turn(restaurant, conversation, customer, "thanks"))
    replay = llm.requests[-1]["messages"]
    assert replay[0]["role"] == "user"
    assert any(b.get("type") == "tool_use" for m in replay if m["role"] == "assistant" for b in m["content"])


async def test_place_order_requires_confirmation(
    session: AsyncSession, restaurant: Restaurant, conversation: Conversation, customer: Customer
) -> None:
    llm = ScriptedLLM(
        [
            tool_call("add_to_cart", {"item": "D01"}),
            tool_call("set_pickup_details", {"pickup_time": "asap", "customer_name": "Jordan"}),
            tool_call("place_order"),  # skipped review_order: must be rejected
            text_response("Let me show you the summary first."),
        ]
    )
    orch = Orchestrator(llm, get_settings())
    result = await orch.run_turn(session, _turn(restaurant, conversation, customer, "fries asap, just place it"))
    assert result.effects.placed_order is None
    tool_results = [
        b
        for m in llm.requests[-1]["messages"]
        if m["role"] == "user" and isinstance(m["content"], list)
        for b in m["content"]
        if b.get("type") == "tool_result"
    ]
    assert "CONFIRMATION_REQUIRED" in tool_results[-1]["content"]


async def test_ungrounded_price_is_corrected(
    session: AsyncSession, restaurant: Restaurant, conversation: Conversation, customer: Customer
) -> None:
    llm = ScriptedLLM(
        [
            text_response("The ribeye is only $16.37 today!"),  # wrong: it's $28.99
            text_response("The ribeye is $17.03."),  # still wrong
        ]
    )
    orch = Orchestrator(llm, get_settings())
    result = await orch.run_turn(session, _turn(restaurant, conversation, customer, "how much is the ribeye"))
    assert result.outbound is not None and result.outbound.text == PRICE_FALLBACK_REPLY
    assert "ungrounded_price" in result.notes


async def test_handoff_pauses_ai(
    session: AsyncSession, restaurant: Restaurant, conversation: Conversation, customer: Customer
) -> None:
    llm = ScriptedLLM(
        [
            tool_call("handoff_to_staff", {"reason": "Customer reports a severe peanut allergy and needs a guarantee"}),
            text_response("I've asked a team member to help you with that."),
        ]
    )
    orch = Orchestrator(llm, get_settings())
    await orch.run_turn(
        session, _turn(restaurant, conversation, customer, "I have a severe peanut allergy, is the fryer shared?")
    )
    assert conversation.ai_paused and conversation.needs_human
    rows = list(await session.scalars(select(Message).where(Message.conversation_id == conversation.id)))
    assert len(rows) == 4  # user turn, assistant tool call, tool result, final answer
