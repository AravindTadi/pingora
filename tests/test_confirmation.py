"""What the customer is told must match what happened to their order.

These go through the webhook and the worker, because both rules depend on what was actually
sent: a turn that fails after changing something still reports the change, and a summary can
only be confirmed once the customer has been sent it.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from app.ai.fake_llm import ScriptedLLM, text_response, tool_call, tool_calls
from app.ai.llm import LLMResponse, LLMUnavailable
from app.ai.orchestrator import FALLBACK_REPLY
from app.channels.types import OutboundMessage, SendResult
from app.db.session import get_sessionmaker, set_tenant
from app.models import Order, OrderStatus
from app.services import hours
from tests.test_api import INBOUND_PATH, INBOUND_URL, _drain, _inbound, _post_signed, _sid, _wa_id

CONFIRM_BUTTONS = ["confirm_order", "edit_order"]


@pytest.fixture(autouse=True)
def always_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker runs on the real clock; these tests are not about opening hours."""
    monkeypatch.setattr(hours, "can_take_orders", lambda restaurant, now=None: True)


class Chat:
    """One customer talking to the sample restaurant."""

    def __init__(self, harness: tuple[Any, ...]) -> None:
        self.client, self.llm, self.sender, self.app = harness
        self.llm: ScriptedLLM
        self.wa_id = _wa_id()
        self.job: Any = None

    async def say(self, text: str, *responses: Any) -> OutboundMessage:
        """One customer message, answered by the scripted model responses."""
        self.llm.queue(*responses)
        fields = _inbound(self.wa_id, _sid(), text)
        response = await _post_signed(self.client, INBOUND_PATH, INBOUND_URL, fields)
        assert response.status_code == 200, response.text
        (self.job,) = await _drain(self.app)
        return self.sender.sent[-1][1]

    async def orders(self) -> list[Order]:
        async with get_sessionmaker()() as session:
            await set_tenant(session, self.job.tenant_id)
            query = select(Order).where(Order.conversation_id == self.job.conversation_id)
            return list(await session.scalars(query))


def _model_down(_: dict[str, Any]) -> LLMResponse:
    raise LLMUnavailable("throttled")


def _refusal(_: dict[str, Any]) -> LLMResponse:
    return LLMResponse(content=[], stop_reason="refusal")


def _complete_cart() -> LLMResponse:
    return tool_calls(
        ("add_to_cart", {"item": "D01"}),
        ("set_pickup_details", {"pickup_time": "asap", "customer_name": "Jordan"}),
    )


async def _chat_with_summary(harness: tuple[Any, ...]) -> Chat:
    chat = Chat(harness)
    summary = await chat.say("fries asap, Jordan", _complete_cart(), text_response("Does this look right?"))
    assert [b.id for b in summary.buttons] == CONFIRM_BUTTONS
    return chat


def _buttons(message: OutboundMessage) -> list[str]:
    return [b.id for b in message.buttons]


# --- A turn that fails after changing something ---------------------------------------------


@pytest.mark.parametrize("failure", [_model_down, _refusal])
async def test_placed_order_is_reported_when_the_model_fails_afterwards(harness, failure) -> None:  # type: ignore[no-untyped-def]
    chat = await _chat_with_summary(harness)
    reply = await chat.say("yes", tool_call("place_order"), failure)

    (order,) = await chat.orders()
    assert f"Order #{order.order_number} is in" in reply.text
    assert "trouble" not in reply.text and "can't help" not in reply.text


async def test_placed_order_is_reported_when_the_price_check_fails(harness) -> None:  # type: ignore[no-untyped-def]
    chat = await _chat_with_summary(harness)
    wrong = text_response("Done, that will be $123.45.")
    reply = await chat.say("yes", tool_call("place_order"), wrong, wrong)

    (order,) = await chat.orders()
    assert f"Order #{order.order_number} is in" in reply.text
    assert "Which item" not in reply.text and "$123.45" not in reply.text


async def test_cancellation_is_reported_when_the_model_fails_afterwards(harness) -> None:  # type: ignore[no-untyped-def]
    chat = await _chat_with_summary(harness)
    await chat.say("yes", tool_call("place_order"), text_response("All set!"))
    reply = await chat.say("cancel my order", tool_call("cancel_order"), _model_down)

    (order,) = await chat.orders()
    assert order.status == OrderStatus.CANCELLED
    assert f"Order #{order.order_number} has been cancelled" in reply.text


async def test_cart_change_is_reported_when_the_model_fails_afterwards(harness) -> None:  # type: ignore[no-untyped-def]
    reply = await Chat(harness).say("fries please", tool_call("add_to_cart", {"item": "D01"}), _model_down)
    assert "Your cart now has: 1 x " in reply.text
    assert "try again" not in reply.text


async def test_handoff_is_reported_when_the_model_fails_afterwards(harness) -> None:  # type: ignore[no-untyped-def]
    reply = await Chat(harness).say("get me a person", tool_call("handoff_to_staff", {"reason": "asked"}), _model_down)
    assert "team member" in reply.text


async def test_model_failure_with_nothing_changed_still_apologises(harness) -> None:  # type: ignore[no-untyped-def]
    reply = await Chat(harness).say("hello", _model_down)
    assert reply.text.startswith(FALLBACK_REPLY)


# --- Only a summary the customer was sent can be confirmed ------------------------------------


async def test_summary_is_still_sent_when_the_model_fails_after_review(harness) -> None:  # type: ignore[no-untyped-def]
    chat = Chat(harness)
    reply = await chat.say("fries asap, Jordan", _complete_cart(), tool_call("review_order"), _model_down)
    assert _buttons(reply) == CONFIRM_BUTTONS
    assert "Total:" in reply.text

    await chat.say("ok", tool_call("place_order"), text_response("All set!"))
    assert len(await chat.orders()) == 1


async def test_summary_prepared_in_the_same_turn_cannot_be_confirmed(harness) -> None:  # type: ignore[no-untyped-def]
    chat = Chat(harness)
    reply = await chat.say(
        "yes",
        _complete_cart(),
        tool_call("review_order"),
        tool_call("place_order"),
        tool_call("place_order"),
        text_response("Please confirm."),
    )
    assert await chat.orders() == []
    assert _buttons(reply) == CONFIRM_BUTTONS


async def test_summary_that_failed_to_send_cannot_be_confirmed(harness, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    chat = Chat(harness)
    delivered = chat.sender.send

    async def rejected(**_: Any) -> SendResult:
        return SendResult(channel_message_id=None, ok=False, error="HTTP 429")

    monkeypatch.setattr(chat.sender, "send", rejected)
    chat.llm.queue(_complete_cart(), text_response("Does this look right?"))
    fields = _inbound(chat.wa_id, _sid(), "fries asap, Jordan")
    await _post_signed(chat.client, INBOUND_PATH, INBOUND_URL, fields)
    await _drain(chat.app)
    monkeypatch.setattr(chat.sender, "send", delivered)

    reply = await chat.say("ok", tool_call("place_order"), text_response("Please confirm."))
    assert await chat.orders() == []
    assert _buttons(reply) == CONFIRM_BUTTONS  # shown now, so it can be confirmed

    await chat.say("ok", tool_call("place_order"), text_response("All set!"))
    assert len(await chat.orders()) == 1


async def test_summary_whose_send_crashed_cannot_be_confirmed(harness, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    chat = Chat(harness)
    delivered = chat.sender.send

    async def crashes(**_: Any) -> SendResult:
        raise RuntimeError("connection reset")

    monkeypatch.setattr(chat.sender, "send", crashes)
    chat.llm.queue(_complete_cart(), text_response("Does this look right?"))
    fields = _inbound(chat.wa_id, _sid(), "fries asap, Jordan")
    await _post_signed(chat.client, INBOUND_PATH, INBOUND_URL, fields)
    with pytest.raises(RuntimeError):
        await _drain(chat.app)
    monkeypatch.setattr(chat.sender, "send", delivered)

    await chat.say("ok", tool_call("place_order"), text_response("Please confirm."))
    assert await chat.orders() == []
