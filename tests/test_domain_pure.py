"""Pure-function tests: state machine, money, hours, webhook parsing, guardrails."""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.ai import guardrails
from app.channels.types import Button, OutboundMessage
from app.integrations.whatsapp.client import WhatsAppClient
from app.integrations.whatsapp.webhook import parse_webhook, verify_signature
from app.models import Actor, OrderStatus
from app.services import hours
from app.services.money import format_money, tax_on
from app.services.order_state import CUSTOMER_CANCELLABLE, allowed_targets, can_transition

TZ = ZoneInfo("America/Chicago")


# --- State machine -----------------------------------------------------------------------------


def test_staff_drives_kitchen_flow() -> None:
    assert can_transition("placed", "confirmed", Actor.STAFF)
    assert can_transition("confirmed", "preparing", Actor.STAFF)
    assert can_transition("preparing", "ready", Actor.STAFF)
    assert can_transition("ready", "completed", Actor.STAFF)


def test_ai_cannot_accept_or_skip_states() -> None:
    assert not can_transition("placed", "confirmed", Actor.AI)
    assert not can_transition("placed", "ready", Actor.STAFF)
    assert not can_transition("completed", "cancelled", Actor.STAFF)


def test_customer_can_cancel_only_before_preparing() -> None:
    assert {OrderStatus.PLACED, OrderStatus.CONFIRMED} == CUSTOMER_CANCELLABLE
    assert not can_transition("preparing", "cancelled", Actor.CUSTOMER)
    assert can_transition("preparing", "cancelled", Actor.STAFF)


def test_allowed_targets() -> None:
    assert set(allowed_targets("placed", Actor.STAFF)) == {
        OrderStatus.CONFIRMED,
        OrderStatus.REJECTED,
        OrderStatus.CANCELLED,
    }


# --- Money -----------------------------------------------------------------------------------------


def test_money_formatting_and_tax() -> None:
    assert format_money(1449) == "$14.49"
    assert format_money(123456) == "$1,234.56"
    assert tax_on(1449, 825) == 120  # 119.54 rounds to 120
    assert tax_on(1000, 825) == 83  # 82.5 rounds half up


# --- Hours -------------------------------------------------------------------------------------------


def _restaurant(**kw):  # type: ignore[no-untyped-def]
    hrs = [SimpleNamespace(day_of_week=d, opens_at=time(11), closes_at=time(22)) for d in range(5)]
    hrs.append(SimpleNamespace(day_of_week=5, opens_at=time(18), closes_at=time(2)))  # Sat, crosses midnight
    defaults = dict(
        timezone="America/Chicago", hours=hrs, prep_time_minutes=20, is_accepting_orders=True, paused_until=None
    )
    return SimpleNamespace(**{**defaults, **kw})


def test_open_and_closed() -> None:
    r = _restaurant()
    assert hours.is_open(r, datetime(2026, 12, 9, 12, 0, tzinfo=TZ))  # Wednesday noon
    assert not hours.is_open(r, datetime(2026, 12, 9, 23, 0, tzinfo=TZ))
    assert not hours.is_open(r, datetime(2026, 12, 13, 12, 0, tzinfo=TZ))  # Sunday


def test_window_crossing_midnight() -> None:
    r = _restaurant()
    assert hours.is_open(r, datetime(2026, 12, 13, 1, 0, tzinfo=TZ))  # Sunday 1am, from Saturday's window


def test_pickup_time_validation() -> None:
    r = _restaurant()
    now = datetime(2026, 12, 9, 18, 0, tzinfo=TZ)
    assert hours.validate_pickup_time(r, datetime(2026, 12, 9, 18, 10, tzinfo=TZ), now)  # too soon
    assert hours.validate_pickup_time(r, datetime(2026, 12, 9, 19, 0, tzinfo=TZ), now) is None
    assert hours.validate_pickup_time(r, datetime(2026, 12, 9, 22, 30, tzinfo=TZ), now)  # after close


def test_parse_local_time() -> None:
    r = _restaurant()
    now = datetime(2026, 12, 9, 18, 0, tzinfo=TZ)
    assert hours.parse_local_time(r, "7:30 pm", now).hour == 19
    assert hours.parse_local_time(r, "19:45", now).minute == 45


# --- WhatsApp (Meta Cloud API adapter; the Twilio adapter is covered in test_twilio.py) ----------------


def test_signature_verification() -> None:
    body = b'{"object":"whatsapp_business_account"}'
    sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    assert verify_signature("secret", body, sig)
    assert not verify_signature("secret", body + b" ", sig)
    assert not verify_signature("secret", body, None)


def test_parse_text_and_button_reply() -> None:
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": "PNID"},
                            "contacts": [{"wa_id": "15125550100", "profile": {"name": "Sam"}}],
                            "messages": [
                                {"from": "15125550100", "id": "wamid.1", "type": "text", "text": {"body": "hi"}},
                                {
                                    "from": "15125550100",
                                    "id": "wamid.2",
                                    "type": "interactive",
                                    "interactive": {
                                        "type": "button_reply",
                                        "button_reply": {"id": "confirm_order", "title": "Confirm order"},
                                    },
                                },
                            ],
                            "statuses": [{"id": "wamid.out", "status": "delivered", "recipient_id": "15125550100"}],
                        },
                    }
                ]
            }
        ],
    }
    parsed = parse_webhook(payload)
    assert [m.text for m in parsed.messages] == ["hi", "[button:confirm_order] Confirm order"]
    assert parsed.messages[0].sender_name == "Sam"
    assert parsed.messages[1].payload_id == "confirm_order"
    assert parsed.statuses[0].status == "delivered"


def test_interactive_payload_has_at_most_three_buttons() -> None:
    msg = OutboundMessage(text="Your order", buttons=[Button(f"b{i}", "A very long button title") for i in range(5)])
    payload = WhatsAppClient.build_payload("15125550100", msg)
    buttons = payload["interactive"]["action"]["buttons"]
    assert len(buttons) == 3
    assert all(len(b["reply"]["title"]) <= 20 for b in buttons)


# --- Guardrails -----------------------------------------------------------------------------------


def test_ungrounded_prices_are_detected() -> None:
    allowed = {1449, 2899}
    assert guardrails.ungrounded_amounts("The burger is $14.49 and the steak $28.99", allowed) == []
    assert guardrails.ungrounded_amounts("That's $12 total", allowed) == ["$12.00"]
