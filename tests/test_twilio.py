"""The Twilio WhatsApp adapter without a database: addresses, signatures, webhook parsing,
TwiML, message splitting and the REST client (against a mock transport, never Twilio)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import ValidationError
from starlette.datastructures import ImmutableMultiDict
from twilio.request_validator import RequestValidator

from app.channels.types import Button, OutboundMessage
from app.config import Settings
from app.integrations.twilio.addresses import sender_digits, to_whatsapp_address, whatsapp_digits
from app.integrations.twilio.client import MAX_BODY, TwilioWhatsAppClient, split_text
from app.integrations.twilio.webhook import (
    EMPTY_TWIML,
    TwilioPayloadError,
    message_twiml,
    parse_form,
    verify_signature,
)
from app.schemas.restaurant import ChannelAccountCreate

ACCOUNT_SID = "AC" + "0123456789abcdef" * 2
AUTH_TOKEN = "test-twilio-auth-token"
URL = "https://pingora.test/v1/webhooks/twilio/whatsapp"
CONTENT_SID = "HX0123456789abcdef0123456789abcdef"


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "twilio_account_sid": ACCOUNT_SID,
        "twilio_auth_token": AUTH_TOKEN,
        "twilio_status_callback_url": "",
        "whatsapp_send_enabled": True,
        **overrides,
    }
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


# --- Addresses ---------------------------------------------------------------------------------


def test_addresses_round_trip() -> None:
    assert whatsapp_digits("whatsapp:+14155238886") == "14155238886"
    assert to_whatsapp_address("14155238886") == "whatsapp:+14155238886"
    assert to_whatsapp_address("+1 (415) 523-8886") == "whatsapp:+14155238886"
    assert to_whatsapp_address("whatsapp:+14155238886") == "whatsapp:+14155238886"
    assert sender_digits("whatsapp:+1 415 523 8886") == "14155238886"


@pytest.mark.parametrize(
    "address",
    [
        "+14155238886",
        "sms:+14155238886",
        "whatsapp:someone",
        "whatsapp:",
        "",
        "whatsapp:+1234567890123456",  # 16 digits: longer than any E.164 number
        "whatsapp:+١٤١٥٥٢٣٨٨٨٦",  # digits, but not ASCII
    ],
)
def test_only_whatsapp_phone_addresses_are_routable(address: str) -> None:
    assert whatsapp_digits(address) is None


# --- Signature ---------------------------------------------------------------------------------


def test_signature_matches_twilios_validator() -> None:
    params = {"MessageSid": "SM1", "From": "whatsapp:+15125550100", "Body": "héllo & goodbye", "NumMedia": "0"}
    signature = RequestValidator(AUTH_TOKEN).compute_signature(URL, params)

    assert verify_signature(AUTH_TOKEN, URL, params, signature)
    assert not verify_signature("another-token", URL, params, signature)
    assert not verify_signature(AUTH_TOKEN, URL + "?x=1", params, signature)
    assert not verify_signature(AUTH_TOKEN, URL, {**params, "Body": "free food"}, signature)
    assert not verify_signature(AUTH_TOKEN, URL, params, None)
    assert not verify_signature(AUTH_TOKEN, URL, params, "")
    assert not verify_signature("", URL, params, signature)


def test_signature_follows_twilios_documented_algorithm() -> None:
    """Computed here by hand, without the SDK: HMAC-SHA1 over the URL followed by every
    field name and value in name order, keyed with the auth token, Base64 encoded."""
    params = {"To": "whatsapp:+14155238886", "Body": "hi", "From": "whatsapp:+15125550100", "MessageSid": "SM1"}
    signed = URL + "".join(name + params[name] for name in sorted(params))
    signature = base64.b64encode(hmac.new(AUTH_TOKEN.encode(), signed.encode(), hashlib.sha1).digest()).decode()
    assert verify_signature(AUTH_TOKEN, URL, params, signature)
    assert not verify_signature(AUTH_TOKEN, URL, {**params, "Body": "hi!"}, signature)


def test_signature_covers_query_string_and_repeated_fields() -> None:
    url = URL + "?tenant=maple"
    form = ImmutableMultiDict([("Tag", "b"), ("Tag", "a"), ("MessageSid", "SM1")])
    signature = RequestValidator(AUTH_TOKEN).compute_signature(url, form)
    assert verify_signature(AUTH_TOKEN, url, form, signature)
    assert not verify_signature(AUTH_TOKEN, URL, form, signature)


# --- Webhook parsing ---------------------------------------------------------------------------


def _inbound(**fields: str) -> dict[str, str]:
    return {
        "MessageSid": "SM123",
        "AccountSid": ACCOUNT_SID,
        "From": "whatsapp:+15125550100",
        "To": "whatsapp:+14155238886",
        "Body": "I want two chicken biryanis",
        "NumMedia": "0",
        "SmsStatus": "received",
        "ProfileName": "Sam",
        "WaId": "15125550100",
        **fields,
    }


def test_parse_inbound_text() -> None:
    parsed = parse_form(_inbound())
    assert parsed.statuses == []
    (message,) = parsed.messages
    assert message.channel == "whatsapp"
    assert message.channel_account_external_id == "14155238886"
    assert message.sender_id == "15125550100"
    assert message.channel_message_id == "SM123"
    assert message.sender_name == "Sam"
    assert (message.kind, message.text, message.payload_id) == ("text", "I want two chicken biryanis", None)


def test_parse_button_reply_uses_the_same_marker_as_meta() -> None:
    (message,) = parse_form(
        _inbound(Body="Confirm order", ButtonText="Confirm order", ButtonPayload="confirm_order")
    ).messages
    assert message.kind == "button"
    assert message.text == "[button:confirm_order] Confirm order"
    assert message.payload_id == "confirm_order"


@pytest.mark.parametrize(
    ("fields", "kind", "text"),
    [
        ({"NumMedia": "1", "MediaContentType0": "image/jpeg", "Body": "like this"}, "image", "[image] like this"),
        ({"NumMedia": "1", "MediaContentType0": "audio/ogg", "Body": ""}, "audio", "[voice note]"),
        (
            {"NumMedia": "1", "MediaContentType0": "application/pdf", "Body": ""},
            "unsupported",
            "[unsupported media: application/pdf]",
        ),
        ({"Latitude": "30.26", "Longitude": "-97.74", "Label": "Home", "Body": ""}, "location", "[location] Home"),
        ({"Body": ""}, "unsupported", "[unsupported message]"),
        ({"Body": "hello", "NumMedia": "not-a-number"}, "text", "hello"),
    ],
)
def test_parse_non_text_messages(fields: dict[str, str], kind: str, text: str) -> None:
    (message,) = parse_form(_inbound(**fields)).messages
    assert (message.kind, message.text) == (kind, text)


def test_parse_status_callback() -> None:
    parsed = parse_form(
        {
            "MessageSid": "SMout",
            "AccountSid": ACCOUNT_SID,
            "From": "whatsapp:+14155238886",
            "To": "whatsapp:+15125550100",
            "MessageStatus": "undelivered",
            "SmsStatus": "undelivered",
            "ErrorCode": "63016",
        }
    )
    assert parsed.messages == []
    (update,) = parsed.statuses
    assert update.channel_account_external_id == "14155238886"  # "From" is our sender on a status callback
    assert update.channel_message_id == "SMout"
    assert (update.status, update.recipient_id, update.error_code) == ("undelivered", "15125550100", "63016")


def test_status_callback_without_recipient_still_parses() -> None:
    (update,) = parse_form({"MessageSid": "SMout", "From": "whatsapp:+14155238886", "MessageStatus": "READ"}).statuses
    assert (update.status, update.recipient_id, update.error_code) == ("read", None, None)


def test_non_phone_addresses_are_skipped_not_misrouted() -> None:
    assert parse_form(_inbound(From="whatsapp:some-user-id")).messages == []
    assert parse_form(_inbound(From="+15125550100", To="+14155238886")).messages == []  # plain SMS


@pytest.mark.parametrize("missing", ["MessageSid", "From", "To"])
def test_missing_required_fields_are_rejected(missing: str) -> None:
    fields = _inbound()
    del fields[missing]
    with pytest.raises(TwilioPayloadError):
        parse_form(fields)


# --- TwiML -------------------------------------------------------------------------------------


def test_twiml() -> None:
    assert EMPTY_TWIML == '<?xml version="1.0" encoding="UTF-8"?><Response />'
    assert message_twiml("Fish & chips <today>") == (
        '<?xml version="1.0" encoding="UTF-8"?><Response><Message>Fish &amp; chips &lt;today&gt;</Message></Response>'
    )


# --- Splitting long messages -------------------------------------------------------------------


def test_short_text_is_one_chunk() -> None:
    assert split_text("  hello  ") == ["hello"]
    assert split_text("   ") == []


def test_long_text_splits_at_line_breaks_and_loses_nothing() -> None:
    lines = [f"{i} x Item number {i} with options  $12.99" for i in range(1, 120)]
    text = "\n".join([*lines, "Total: $1,545.81"])
    chunks = split_text(text)
    assert len(chunks) > 1
    assert all(len(chunk) <= MAX_BODY for chunk in chunks)
    assert "\n".join(chunks) == text  # every line survives, in order, none cut in half
    assert chunks[-1].endswith("Total: $1,545.81")


def test_split_falls_back_to_spaces_then_hard_cuts() -> None:
    assert split_text("aaaa bbbb cccc", limit=9) == ["aaaa bbbb", "cccc"]
    assert split_text("abcdefghij", limit=4) == ["abcd", "efgh", "ij"]
    assert split_text("ab\ncd", limit=2) == ["ab", "cd"]


# --- REST client -------------------------------------------------------------------------------


class _Twilio:
    """A stand-in for api.twilio.com that records each request."""

    def __init__(self, status: int = 201, body: dict | None = None) -> None:
        self.status = status
        self.body = body
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = self.body if self.body is not None else {"sid": f"SM{len(self.requests):032d}", "status": "queued"}
        return httpx.Response(self.status, json=body)

    def forms(self) -> list[dict[str, str]]:
        return [{k: v[0] for k, v in parse_qs(r.content.decode()).items()} for r in self.requests]


def _client(twilio: _Twilio, **overrides: object) -> TwilioWhatsAppClient:
    return TwilioWhatsAppClient(_settings(**overrides), http=httpx.AsyncClient(transport=httpx.MockTransport(twilio)))


async def test_send_posts_a_form_to_the_messages_resource() -> None:
    twilio = _Twilio()
    client = _client(twilio, twilio_status_callback_url="https://pingora.test/v1/webhooks/twilio/status")
    result = await client.send(
        account_external_id="14155238886",
        recipient_id="15125550100",
        message=OutboundMessage(text="Your order is ready!"),
    )

    assert result.ok and result.channel_message_id == "SM" + "0" * 31 + "1"
    (request,) = twilio.requests
    assert request.method == "POST"
    assert str(request.url) == f"https://api.twilio.com/2010-04-01/Accounts/{ACCOUNT_SID}/Messages.json"
    assert request.headers["authorization"] == httpx.BasicAuth(ACCOUNT_SID, AUTH_TOKEN)._auth_header
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert twilio.forms() == [
        {
            "From": "whatsapp:+14155238886",
            "To": "whatsapp:+15125550100",
            "Body": "Your order is ready!",
            "StatusCallback": "https://pingora.test/v1/webhooks/twilio/status",
        }
    ]


async def test_buttons_become_typed_reply_hints() -> None:
    twilio = _Twilio()
    message = OutboundMessage(
        text="1 x Classic Cheeseburger\nTotal: $15.69",
        buttons=[Button("confirm_order", "Confirm order"), Button("edit_order", "Edit order")],
    )
    await _client(twilio).send(account_external_id="14155238886", recipient_id="15125550100", message=message)
    (form,) = twilio.forms()
    assert form["Body"] == "1 x Classic Cheeseburger\nTotal: $15.69\n\nReply 'Confirm order' / Reply 'Edit order'"
    assert "StatusCallback" not in form  # no callback URL configured


async def test_long_message_is_sent_in_order_and_reports_the_last_sid() -> None:
    twilio = _Twilio()
    text = "\n".join(f"line {i:04d} " + "x" * 60 for i in range(60))
    result = await _client(twilio).send(
        account_external_id="14155238886", recipient_id="15125550100", message=OutboundMessage(text=text)
    )
    bodies = [form["Body"] for form in twilio.forms()]
    assert len(bodies) > 1 and all(len(body) <= MAX_BODY for body in bodies)
    assert "\n".join(bodies) == text
    assert result.ok and result.channel_message_id == f"SM{len(bodies):032d}"


async def test_rejected_send_reports_twilios_error_code_and_stops() -> None:
    twilio = _Twilio(status=400, body={"code": 63016, "message": "Outside the allowed window", "status": 400})
    text = "\n".join("y" * 70 for _ in range(60))  # would be several messages
    result = await _client(twilio).send(
        account_external_id="14155238886", recipient_id="15125550100", message=OutboundMessage(text=text)
    )
    assert not result.ok and result.channel_message_id is None
    assert result.error == "HTTP 400 (Twilio error 63016)"
    assert len(twilio.requests) == 1  # nothing more is sent after a failure


async def test_network_error_is_a_failed_send_without_retry() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("timed out", request=request)

    client = TwilioWhatsAppClient(_settings(), http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    result = await client.send(
        account_external_id="14155238886", recipient_id="15125550100", message=OutboundMessage(text="hi")
    )
    assert not result.ok and calls == 1


async def test_non_json_error_body_is_handled() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>Bad Gateway</html>")

    client = TwilioWhatsAppClient(_settings(), http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    result = await client.send(
        account_external_id="14155238886", recipient_id="15125550100", message=OutboundMessage(text="hi")
    )
    assert not result.ok and result.error == "HTTP 502"


@pytest.mark.parametrize(
    "overrides",
    [
        {"whatsapp_send_enabled": False},
        {"twilio_account_sid": "ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"},  # the .env.example placeholder
        {"twilio_account_sid": ""},
        {"twilio_auth_token": ""},
    ],
)
async def test_nothing_is_sent_when_disabled_or_not_configured(overrides: dict[str, object]) -> None:
    twilio = _Twilio()
    result = await _client(twilio, **overrides).send(
        account_external_id="14155238886", recipient_id="15125550100", message=OutboundMessage(text="hi")
    )
    assert twilio.requests == []
    assert result.channel_message_id is None
    assert result.ok is (overrides == {"whatsapp_send_enabled": False})


async def test_template_is_sent_by_content_sid_with_numbered_variables() -> None:
    twilio = _Twilio()
    result = await _client(twilio).send_template(
        account_external_id="14155238886",
        recipient_id="15125550100",
        template_name=CONTENT_SID,
        language="en_US",
        params=["1042", "Maple Street Grill"],
    )
    assert result.ok
    (form,) = twilio.forms()
    assert form["ContentSid"] == CONTENT_SID and "Body" not in form
    assert json.loads(form["ContentVariables"]) == {"1": "1042", "2": "Maple Street Grill"}
    assert (form["From"], form["To"]) == ("whatsapp:+14155238886", "whatsapp:+15125550100")


async def test_template_must_be_a_content_sid() -> None:
    twilio = _Twilio()
    result = await _client(twilio).send_template(
        account_external_id="14155238886",
        recipient_id="15125550100",
        template_name="order_ready",
        language="en_US",
        params=[],
    )
    assert not result.ok and twilio.requests == []


async def test_mark_read_is_a_no_op() -> None:
    twilio = _Twilio()
    await _client(twilio).mark_read(account_external_id="14155238886", channel_message_id="SM1")
    assert twilio.requests == []


# --- Settings and schemas ----------------------------------------------------------------------


def test_twilio_is_the_default_provider() -> None:
    assert Settings.model_fields["whatsapp_provider"].default == "twilio"


def test_placeholder_credentials_are_not_configured() -> None:
    assert _settings().twilio_credentials_configured
    assert not _settings(twilio_account_sid="ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx").twilio_credentials_configured
    assert not _settings(twilio_auth_token="").twilio_credentials_configured
    with pytest.raises(ValidationError):
        _settings(environment="production", twilio_account_sid="ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")


def test_production_requires_signatures_and_no_test_reply() -> None:
    with pytest.raises(ValidationError):
        _settings(environment="production", twilio_verify_signature=False)
    with pytest.raises(ValidationError):
        _settings(environment="production", twilio_connectivity_test_reply="hello")
    assert _settings(environment="production").is_production


def test_channel_external_id_is_normalized_to_digits() -> None:
    assert ChannelAccountCreate(external_id="whatsapp:+1 415 523 8886").external_id == "14155238886"
    assert ChannelAccountCreate(external_id="111222333444555").external_id == "111222333444555"
    with pytest.raises(ValidationError):
        ChannelAccountCreate(external_id="whatsapp:")
