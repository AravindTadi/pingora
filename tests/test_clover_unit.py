"""Clover adapter, pure parts: configuration guards, HTTP error classification, pagination,
token answers, catalog normalization, order payloads and webhook parsing. No database."""

from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.integrations.pos.clover import catalog, orders, webhook
from app.integrations.pos.clover.client import CloverClient, merchant_path
from app.integrations.pos.clover.config import CloverConfig
from app.integrations.pos.clover.oauth import parse_token_response
from app.integrations.pos.types import (
    CatalogModifier,
    CatalogModifierGroup,
    Execution,
    ExternalLine,
    ExternalOrder,
    PosAuthError,
    PosError,
    PosLine,
    PosOrderRequest,
)

CALLBACK = "/v1/integrations/clover/oauth/callback"


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {"clover_enabled": True, "clover_client_id": "APP", "_env_file": None}
    return Settings(**{**base, **overrides})  # type: ignore[arg-type]


# --- Configuration -----------------------------------------------------------------------------


def test_hosts_follow_the_environment_and_cannot_be_mixed() -> None:
    sandbox = CloverConfig.from_settings(_settings())
    assert sandbox.api_base_url == "https://apisandbox.dev.clover.com"
    assert sandbox.authorize_base_url == "https://sandbox.dev.clover.com"
    production = CloverConfig.from_settings(_settings(environment="production", clover_env="production", **_PROD))
    assert production.api_base_url == "https://api.clover.com"
    assert production.authorize_base_url == "https://www.clover.com"
    assert "s3cret" not in repr(CloverConfig.from_settings(_settings(clover_client_secret="s3cret")))


_PROD = {
    "twilio_account_sid": "AC" + "0123456789abcdef" * 2,
    "twilio_auth_token": "t",
    "twilio_verify_signature": True,
    "twilio_connectivity_test_reply": "",
}


@pytest.mark.parametrize(
    "overrides",
    [
        {"clover_api_base_url": "https://api.clover.com"},  # production host with sandbox credentials
        {"clover_authorize_base_url": "https://www.clover.com"},
        {"clover_api_base_url": "https://evil.example"},
        {"clover_env": "production"},  # a development deployment never talks to live merchants
        {"clover_redirect_uri": f"http://pingora.example{CALLBACK}"},  # not https
        {"clover_redirect_uri": "https://pingora.example/somewhere/else"},
        {"clover_user_agent": " "},
        {"environment": "production", **_PROD, "clover_env": "production", "clover_sandbox_test_access_token": "t"},
        {"environment": "production", **_PROD, "clover_webhook_setup_mode": True},
        {
            "environment": "production",
            **_PROD,
            "clover_env": "production",
            "clover_api_base_url": "https://apisandbox.dev.clover.com",
        },
    ],
)
def test_unsafe_configuration_is_refused_at_startup(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _settings(**overrides)


def test_local_http_callback_is_for_the_sandbox_only_and_flags_default_off() -> None:
    local = CloverConfig.from_settings(_settings(clover_redirect_uri=f"http://localhost:8000{CALLBACK}"))
    assert local.cookie_secure is False and local.cookie_path == "/v1/integrations/clover"
    assert local.start_url("cla_x").startswith("http://localhost:8000/v1/integrations/clover/oauth/start?attempt=")
    defaults = Settings(_env_file=None)  # type: ignore[call-arg]
    assert not any(
        [
            defaults.clover_enabled,
            defaults.clover_quote_enabled,
            defaults.clover_create_orders_enabled,
            defaults.clover_print_enabled,
            defaults.clover_webhook_setup_mode,
        ]
    )


# --- HTTP client -------------------------------------------------------------------------------


def _client(handler: object, sleeps: list[float] | None = None) -> CloverClient:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]
    return CloverClient(CloverConfig.from_settings(_settings()), http, sleep=sleep)


@pytest.mark.parametrize(
    ("answer", "code", "execution", "retryable"),
    [
        (httpx.Response(400, json={"message": "no"}), "REJECTED", Execution.NOT_EXECUTED, False),
        (httpx.Response(404), "NOT_FOUND", Execution.NOT_EXECUTED, False),
        (httpx.Response(429, headers={"retry-after": "3"}), "RATE_LIMITED", Execution.NOT_EXECUTED, True),
        (httpx.Response(500), "PROVIDER_ERROR", Execution.UNKNOWN, True),
        (httpx.Response(200, text="<html>"), "MALFORMED_RESPONSE", Execution.UNKNOWN, False),
        (
            httpx.Response(302, headers={"location": "https://evil.example"}),
            "UNEXPECTED_REDIRECT",
            Execution.NOT_EXECUTED,
            False,
        ),
        (httpx.ConnectError("refused"), "NETWORK_CONNECT", Execution.NOT_EXECUTED, True),
        (httpx.ReadTimeout("slow"), "NETWORK_TIMEOUT", Execution.UNKNOWN, True),
        (httpx.RemoteProtocolError("reset"), "NETWORK_ERROR", Execution.UNKNOWN, True),
    ],
)
async def test_a_mutation_is_sent_once_and_its_failure_classified(
    answer: object, code: str, execution: Execution, retryable: bool
) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if isinstance(answer, Exception):
            raise answer
        assert isinstance(answer, httpx.Response)
        return answer

    with pytest.raises(PosError) as raised:
        await _client(handler).request(
            "POST", merchant_path("M1", "atomic_order", "orders"), operation="create", safe=False, token="tok", json={}
        )
    error = raised.value
    assert (error.code, error.execution, error.retryable) == (code, execution, retryable)
    assert len(calls) == 1  # never repeated, whatever the failure
    assert calls[0].headers["authorization"] == "Bearer tok" and calls[0].headers["user-agent"] == "Pingora/1.0"
    if code == "RATE_LIMITED":
        assert error.retry_after == 3.0
    assert "tok" not in str(error) and "tok" not in error.message


@pytest.mark.parametrize("status", [401, 403])
async def test_auth_failures_are_their_own_kind(status: int) -> None:
    with pytest.raises(PosAuthError) as raised:
        await _client(lambda request: httpx.Response(status)).request(
            "GET", "/v3/merchants/M1", operation="m", safe=True
        )
    assert raised.value.code == ("UNAUTHORIZED" if status == 401 else "FORBIDDEN")


async def test_reads_are_retried_with_backoff_and_honour_retry_after() -> None:
    answers = [
        httpx.Response(429, headers={"retry-after": "2"}),
        httpx.Response(503),
        httpx.Response(200, json={"id": "M1"}),
    ]
    sleeps: list[float] = []
    client = _client(lambda request: answers.pop(0), sleeps)
    assert await client.request("GET", "/v3/merchants/M1", operation="m", safe=True) == {"id": "M1"}
    assert sleeps[0] == 2.0 and len(sleeps) == 2 and all(s <= 8.0 for s in sleeps)

    always = _client(lambda request: httpx.Response(503), sleeps)
    with pytest.raises(PosError):
        await always.request("GET", "/v3/merchants/M1", operation="m", safe=True)


async def test_pagination_reads_every_page_and_refuses_a_partial_list() -> None:
    rows = [{"id": f"I{n:04d}"} for n in range(450)]
    seen: list[tuple[int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        limit, offset = int(request.url.params["limit"]), int(request.url.params["offset"])
        seen.append((limit, offset))
        # A row moved between pages while we were reading: it must not be counted twice.
        extra = [rows[0]] if offset else []
        return httpx.Response(200, json={"elements": extra + rows[offset : offset + limit - len(extra)]})

    client = _client(handler)
    got = await client.get_all("/v3/merchants/M1/items", operation="items", token="t", page_size=200)
    assert len(got) == len({row["id"] for row in got}) and seen[0] == (200, 0) and seen[1] == (200, 200)
    with pytest.raises(PosError) as raised:
        await client.get_all("/v3/merchants/M1/items", operation="items", token="t", page_size=100, max_pages=2)
    assert raised.value.code == "INCOMPLETE_LIST"


def test_path_segments_are_encoded() -> None:
    assert merchant_path("M1", "orders", "a/b?c") == "/v3/merchants/M1/orders/a%2Fb%3Fc"


# --- Tokens ------------------------------------------------------------------------------------


def test_token_answer_is_validated_and_expirations_are_seconds() -> None:
    good = {
        "access_token": "a",
        "access_token_expiration": 1_900_000_000,
        "refresh_token": "r",
        "refresh_token_expiration": 1_950_000_000,
    }
    tokens = parse_token_response(good)
    assert (tokens.access_expires_at, tokens.refresh_expires_at) == (1_900_000_000, 1_950_000_000)
    assert "'a'" not in repr(tokens) and "'r'" not in repr(tokens)  # tokens stay out of reprs and logs
    for broken in (
        {**good, "access_token_expiration": 1_900_000_000_000},  # milliseconds
        {**good, "refresh_token": ""},
        {**good, "access_token": None},
        {**good, "access_token_expiration": "soon"},
        ["not", "an", "object"],
    ):
        with pytest.raises(PosError) as raised:
            parse_token_response(broken)
        # Clover may have issued the pair: this is an unknown outcome, not a clean refusal.
        assert raised.value.execution is Execution.UNKNOWN


# --- Catalog -----------------------------------------------------------------------------------


def _group(group_id: str, minimum: int, available: int, maximum: int | None = None) -> CatalogModifierGroup:
    modifiers = [CatalogModifier(id=f"{group_id}M{n}", name=f"m{n}", available=n < available) for n in range(3)]
    return CatalogModifierGroup(
        id=group_id, name=group_id, min_required=minimum, max_allowed=maximum, modifiers=modifiers
    )


def test_only_items_that_can_be_ordered_safely_are_kept() -> None:
    def item(item_id: str, **extra: object) -> dict[str, object]:
        return {"id": item_id, "name": item_id.title(), "price": 500, "priceType": "FIXED", **extra}

    def groups(*ids: str) -> dict[str, object]:
        return {"elements": [{"id": i} for i in ids]}

    snapshot = catalog.normalize_catalog(
        merchant={"id": "M1", "name": "Synthetic"},
        categories=[{"id": "C1", "name": "Food", "sortOrder": 2}, {"id": "C2", "name": "Gone", "deleted": True}],
        items=[
            item("ok", categories=groups("C1", "C2"), modifierGroups=groups("G1")),
            item("soldout", available=False),
            item("hidden", hidden=True),
            item("deleted", deleted=True),
            item("variable", priceType="VARIABLE"),
            item("weighed", priceType="PER_UNIT"),
            item("free", price=None),
            item("unknowngroup", modifierGroups=groups("G404")),
            item("stuck", modifierGroups=groups("G2")),
            item("manygroups", modifierGroups=groups(*[f"X{n}" for n in range(100)])),
        ],
        modifier_groups=[_group("G1", 1, 3, 1), _group("G2", 2, 1), _group("G3", 0, 3)],
        order_types=[
            {"id": "T1", "label": "Pickup"},
            {"id": "T2", "labelKey": "com.clover.order.type.dine_in", "isDefault": True},
            {"id": "T3", "label": "Old", "isDeleted": True},
        ],
    )
    assert [(i.id, i.available, i.category_ids, i.modifier_group_ids) for i in snapshot.items] == [
        ("ok", True, ["C1"], ["G1"]),
        ("soldout", False, [], []),
    ]
    assert [g.id for g in snapshot.modifier_groups] == ["G1"]  # only groups an orderable item uses
    assert sorted(issue["code"] for issue in snapshot.issues) == [
        "GROUP_UNSATISFIABLE",
        "INVALID_PRICE",
        "ITEM_HIDDEN",
        "MODIFIER_GROUPS_INCOMPLETE",
        "MODIFIER_GROUPS_INCOMPLETE",
        "REQUIRED_CHOICE_UNAVAILABLE",
        "UNSUPPORTED_PRICE_TYPE",
        "UNSUPPORTED_PRICE_TYPE",
    ]
    assert [(t.id, t.label, t.is_default) for t in snapshot.order_types] == [
        ("T1", "Pickup", False),
        ("T2", "com.clover.order.type.dine_in", True),
    ]
    # The stored form round-trips, and the checksum only changes when the catalog does.
    again = type(snapshot).from_dict(snapshot.to_dict())
    assert again.checksum() == snapshot.checksum()
    again.items[0].price_minor += 1
    assert again.checksum() != snapshot.checksum()


def test_long_nested_modifier_lists_are_read_again_on_their_own() -> None:
    short = {"id": "G1", "name": "g", "modifiers": {"elements": [{"id": f"M{n}", "name": "m"} for n in range(99)]}}
    full = {"id": "G2", "name": "g", "modifiers": {"elements": [{"id": f"M{n}", "name": "m"} for n in range(100)]}}
    assert not catalog.needs_modifier_refetch(short) and catalog.needs_modifier_refetch(full)
    group = catalog.normalize_modifier_group(
        {"id": "G", "name": "Size", "minRequired": 1, "maxAllowed": 0},
        [
            {"id": "M1", "name": "Small", "price": 0},
            {"id": "M2", "name": "Large", "price": 150, "available": False},
            {"name": "no id"},
        ],
    )
    assert group is not None and group.max_allowed is None and group.min_required == 1
    assert [(m.id, m.price_minor, m.available) for m in group.modifiers] == [("M1", 0, True), ("M2", 150, False)]


# --- Orders ------------------------------------------------------------------------------------


def _request(**overrides: object) -> PosOrderRequest:
    values: dict[str, object] = {
        "order_type_id": "T1",
        "title": "PG12-9F3A1C2B",
        "note": "WhatsApp pickup 7:00 PM | Priya",
        "lines": [PosLine("I1", ["M1", "M2"], "no onions"), PosLine("I1", ["M3"], None), PosLine("I2", [], None)],
        "currency": "USD",
        "expected_total_minor": 2500,
    }
    return PosOrderRequest(**{**values, **overrides})  # type: ignore[arg-type]


def test_order_cart_carries_ids_and_notes_only() -> None:
    hostile = "Extra napkins\n\x1b[31m<script>alert(1)</script>" + "x" * 400
    body = orders.build_order_cart(_request(lines=[PosLine("I1", ["M1"], hostile), PosLine("I1", ["M3"], None)]))
    assert body == {
        "orderCart": {
            "orderType": {"id": "T1"},
            "title": "PG12-9F3A1C2B",
            "note": "WhatsApp pickup 7:00 PM | Priya",
            "lineItems": [
                {
                    "item": {"id": "I1"},
                    "note": body["orderCart"]["lineItems"][0]["note"],
                    "modifications": [{"modifier": {"id": "M1"}}],
                },
                {"item": {"id": "I1"}, "modifications": [{"modifier": {"id": "M3"}}]},
            ],
        }
    }
    note = body["orderCart"]["lineItems"][0]["note"]
    assert len(note) == 255 and note.isprintable() and "\n" not in note
    for forbidden in ("price", "total", "tax", "printed", "payment", "state"):
        assert forbidden not in str(body).lower().replace("pickup", "")
    with pytest.raises(PosError):
        orders.build_order_cart(_request(lines=[]))
    with pytest.raises(PosError):
        orders.build_order_cart(_request(lines=[PosLine("I1", [], None)] * 3001))
    assert _request().payload_hash() == _request().payload_hash() != _request(note="other").payload_hash()


def _order(**overrides: object) -> ExternalOrder:
    values: dict[str, object] = {
        "id": "O1",
        "total_minor": 2500,
        "currency": "USD",
        "state": "open",
        "payment_state": "OPEN",
        "title": "PG12-9F3A1C2B",
        "lines": [
            ExternalLine("L1", "I2", False, []),
            ExternalLine("L2", "I1", False, ["M3"]),
            ExternalLine("L3", "I1", False, ["M2", "M1"]),
        ],
    }
    return ExternalOrder(**{**values, **overrides})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("order", "problem"),
    [
        (_order(), None),
        (_order(payment_state=None, currency=None), None),
        (_order(lines=None), "ORDER_UNREADABLE"),
        (
            _order(lines=[ExternalLine("L1", "I1", False, ["M1", "M2"]), ExternalLine("L2", "I1", False, ["M3"])]),
            "ITEMS_MISMATCH",
        ),
        (
            # Same items, but the two burgers' modifiers were swapped around or dropped.
            _order(
                lines=[
                    ExternalLine("L1", "I2", False, []),
                    ExternalLine("L2", "I1", False, ["M1"]),
                    ExternalLine("L3", "I1", False, ["M2", "M3"]),
                ]
            ),
            "MODIFIERS_MISMATCH",
        ),
        (
            _order(
                lines=[
                    ExternalLine("L", "I2", False, None),
                    ExternalLine("L", "I1", False, None),
                    ExternalLine("L", "I1", False, None),
                ]
            ),
            "MODIFIERS_UNVERIFIED",
        ),
        (_order(currency="CAD"), "CURRENCY_MISMATCH"),
        (_order(total_minor=2501), "TOTAL_MISMATCH"),
        (_order(total_minor=None), "TOTAL_MISMATCH"),
        (_order(payment_state="PAID"), "UNEXPECTED_PAYMENT_STATE"),
        (_order(state=None), "ORDER_HIDDEN"),
    ],
)
def test_order_verification(order: ExternalOrder, problem: str | None) -> None:
    assert orders.verify_order(_request(), order) == problem


def test_clover_answers_are_parsed_defensively() -> None:
    parsed = orders.parse_order(
        {
            "id": "O1",
            "total": 2500,
            "currency": "USD",
            "state": "open",
            "paymentState": "OPEN",
            "lineItems": {
                "elements": [
                    {
                        "id": "L1",
                        "item": {"id": "I1"},
                        "printed": True,
                        "modifications": {"elements": [{"modifier": {"id": "M1"}}]},
                    },
                    {"id": "L2", "item": {"id": "I2"}, "printed": False},
                ]
            },
        }
    )
    assert parsed.lines is not None and [line.modifier_ids for line in parsed.lines] == [["M1"], None]
    assert orders.printed_summary(parsed) == "some"
    assert orders.printed_summary(orders.parse_order({"id": "O1"})) == "none"
    assert orders.parse_order({"id": "O1", "total": "25.00"}).total_minor is None  # never coerced

    assert orders.parse_quote({"total": 2500}).total_minor == 2500
    assert orders.parse_quote({"orderCart": {"total": 2500}}).subtotal_minor is None
    priced = orders.parse_quote(
        {
            "total": 2500,
            "orderCart": {"lineItems": [{"price": 1000, "modifications": [{"amount": 200}]}, {"price": 1100}]},
        }
    )
    assert priced.subtotal_minor == 2300
    for unusable in ({}, {"total": -1}, {"total": "2500"}, {"orderCart": {"lineItems": []}}, None):
        with pytest.raises(PosError) as raised:
            orders.parse_quote(unusable)
        assert raised.value.code == "QUOTE_UNAVAILABLE"

    # A 2xx create without an id very likely created something: unknown, never "failed".
    with pytest.raises(PosError) as raised:
        orders.parse_created_order({"orderCart": {}})
    assert raised.value.execution is Execution.UNKNOWN
    event = orders.parse_print_event(
        {"id": "P1", "state": "CREATED", "orderRef": {"id": "O1"}, "deviceRef": {"id": "D1"}}
    )
    assert (event.id, event.state, event.order_id, event.device_id) == ("P1", "CREATED", "O1", "D1")


# --- Webhooks ----------------------------------------------------------------------------------


def test_webhook_auth_is_constant_time_and_never_open() -> None:
    assert webhook.verify_auth("code", "code")
    assert not webhook.verify_auth("code", "Code") and not webhook.verify_auth("code", None)
    assert not webhook.verify_auth("", "") and not webhook.verify_auth("", "anything")
    assert webhook.verification_code({"verificationCode": "abc"}) == "abc"
    assert webhook.verification_code({"verificationCode": "abc", "appId": "A"}) is None
    assert webhook.verification_code({"verificationCode": 5}) is None


def test_webhook_notification_parsing() -> None:
    body = {
        "appId": "APP",
        "merchants": {
            "M1": [
                {"objectId": "O:ORDER1", "type": "CREATE", "ts": 1537970958000},
                {"objectId": "I:ITEM1", "type": "DELETE", "ts": 1537970958001},
                {"objectId": "ZZ:FUTURE", "type": "UPDATE", "ts": 1},  # a key this app does not know
                {"objectId": "O:bad id!", "type": "UPDATE", "ts": 1},
            ],
            "M2": [],
        },
    }
    parsed = webhook.parse_notification(body)
    assert parsed.app_id == "APP" and list(parsed.merchants) == ["M1", "M2"]
    assert [(e.key, e.object_id, e.type, e.ts_ms) for e in parsed.merchants["M1"]] == [
        ("O", "ORDER1", "CREATE", 1537970958000),
        ("I", "ITEM1", "DELETE", 1537970958001),
    ]
    for broken in (
        [],
        {"appId": "APP"},
        {"appId": "APP", "merchants": {"M 1": []}},
        {"appId": "APP", "merchants": {"M1": [{"objectId": "O:1", "type": "EXPLODE", "ts": 1}]}},
        {"appId": "APP", "merchants": {"M1": [{"objectId": "O:1", "type": "UPDATE", "ts": "now"}]}},
        {"appId": "APP", "merchants": {"M1": [{"objectId": "O:1", "type": "UPDATE", "ts": 1}] * 2001}},
    ):
        with pytest.raises(webhook.WebhookPayloadError):
            webhook.parse_notification(broken)
