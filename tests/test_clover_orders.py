"""Orders routed to Clover: create once, verify, print once, reconcile; against real Postgres
and a fake Clover (see tests/clover_support.py: synthetic data, documented shapes only)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select, update

from app.db.session import get_sessionmaker, set_tenant
from app.models import (
    OutboxEvent,
    PosAuditLog,
    PosCreateStatus,
    PosOperation,
    PosOperationStatus,
    PosOrderLink,
    PosPrintStatus,
    PrintJob,
    Restaurant,
)
from app.services import cart as cart_service
from app.services import catalog, conversations
from app.services import pos_orders as pos_orders_service
from tests.clover_support import (
    BACON,
    BURGER,
    MEDIUM,
    PICKUP,
    TEA,
    WEBHOOK_AUTH,
    CloverApp,
    FakeClover,
    clover_app,
    connect,
    load_connection,
    load_link,
    new_restaurant,
    place_order,
)
from tests.conftest import ADMIN_HEADERS, new_number, new_wa_id

pytestmark = pytest.mark.usefixtures("engine_ready")

CREATE, PRINT = "atomic_order/orders", "print_event"


async def _routed_order(ctx: CloverApp, **settings: object) -> tuple[str, uuid.UUID]:
    _, rid = await new_restaurant(ctx.client)
    await connect(ctx, rid, **settings)
    return rid, await place_order(rid)


async def _events(rid: str, order_id: uuid.UUID) -> list[str]:
    """Reasons of the staff alerts raised for an order."""
    async with get_sessionmaker()() as s:
        r = await s.get(Restaurant, uuid.UUID(rid))
        assert r is not None
        await set_tenant(s, r.tenant_id)
        rows = await s.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.event_type == "pos.action_required", OutboxEvent.aggregate_id == order_id)
            .order_by(OutboxEvent.created_at)
        )
        return [row.payload["reason"] for row in rows]


async def _audit(rid: str, order_id: uuid.UUID) -> list[str]:
    async with get_sessionmaker()() as s:
        r = await s.get(Restaurant, uuid.UUID(rid))
        assert r is not None
        await set_tenant(s, r.tenant_id)
        rows = await s.scalars(
            select(PosAuditLog.action).where(PosAuditLog.order_id == order_id).order_by(PosAuditLog.created_at)
        )
        return list(rows)


# --- The normal path ---------------------------------------------------------------------------


async def test_order_is_created_verified_and_printed_once() -> None:
    fake = FakeClover()
    fake.auto_mark_printed = True
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)

        link, operations, order = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.QUEUED and len(operations) == 1
        assert link.expected_total_minor == order.total_minor

        await ctx.work(2)  # pass 1: create and verify; pass 2: the one automatic print
        link, _, _ = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.CREATED and link.verified_at is not None
        assert link.print_status == PosPrintStatus.ACCEPTED  # asked, not yet evidence of paper

        ctx.advance(seconds=6)
        await ctx.work(3)
        link, operations, _ = await load_link(rid, order_id)
        assert link.print_status == PosPrintStatus.CONFIRMED and link.action_required_reason is None
        assert link.provider_payment_state == "OPEN"
        assert [op.status for op in operations] == [PosOperationStatus.SUCCEEDED] * 2
        assert fake.count("POST", CREATE) == 1 and fake.count("POST", PRINT) == 1

        # Exactly what the customer confirmed, in Clover's ids: one line per unit, no prices.
        created = next(body for _, path, body in fake.bodies if path.endswith(CREATE))
        cart = created["orderCart"]
        assert cart["orderType"] == {"id": PICKUP} and cart["title"] == link.correlation_key
        assert [line["item"]["id"] for line in cart["lineItems"]] == [BURGER, BURGER, TEA]
        assert cart["lineItems"][0]["modifications"] == [{"modifier": {"id": MEDIUM}}, {"modifier": {"id": BACON}}]
        assert "price" not in str(cart) and "printed" not in str(cart) and "1512555" not in str(cart)
        assert fake.orders[link.provider_order_id]["total"] == order.total_minor
        assert await _events(rid, order_id) == []
        assert await _audit(rid, order_id) == [
            "order_queued",
            "order_created",
            "order_verified",
            "print_requested",
            "print_confirmed",
        ]

        status = await ctx.client.get(f"/v1/restaurants/{rid}/orders/{order_id}/pos", headers=ADMIN_HEADERS)
        assert status.status_code == 200
        view = status.json()
        assert view["status"] == "created" and view["verified"] and view["print_status"] == "confirmed"
        assert view["provider_order_id"] == link.provider_order_id and view["action_required"] is None


async def test_clover_order_gets_no_standalone_print_job_and_others_still_do() -> None:
    async with clover_app() as ctx:
        _, rid = await new_restaurant(ctx.client)
        station = await ctx.client.post(
            f"/v1/restaurants/{rid}/print-stations", headers=ADMIN_HEADERS, json={"name": "Counter"}
        )
        assert station.status_code == 201
        await connect(ctx, rid)
        routed = await place_order(rid)
        # Owner switches order routing off: the next order is a plain Pingora order again.
        off = await ctx.client.patch(
            f"/v1/restaurants/{rid}/integrations/clover/settings", headers=ADMIN_HEADERS, json={"create_orders": False}
        )
        assert off.status_code == 200
        standalone = await place_order(rid, [("Fries", 1, [])])

        async with get_sessionmaker()() as s:
            r = await s.get(Restaurant, uuid.UUID(rid))
            assert r is not None
            await set_tenant(s, r.tenant_id)
            jobs = {
                order_id: await s.scalar(
                    select(func.count()).select_from(PrintJob).where(PrintJob.order_id == order_id)
                )
                for order_id in (routed, standalone)
            }
            links = await s.scalar(
                select(func.count()).select_from(PosOrderLink).where(PosOrderLink.order_id == standalone)
            )
        assert jobs == {routed: 0, standalone: 1} and links == 0
        missing = await ctx.client.get(f"/v1/restaurants/{rid}/orders/{standalone}/pos", headers=ADMIN_HEADERS)
        assert missing.status_code == 404 and missing.json()["detail"]["error"] == "ORDER_NOT_ON_POS"


@pytest.mark.parametrize("flag", ["clover_create_orders_enabled", "clover_print_enabled"])
async def test_platform_flags_gate_writes(flag: str) -> None:
    async with clover_app(**{flag: False}) as ctx:
        rid, order_id = await _routed_order(ctx)
        await ctx.work(3)
        if flag == "clover_create_orders_enabled":
            # Not routed at all: nothing was queued for Clover and nothing was sent.
            async with get_sessionmaker()() as s:
                r = await s.get(Restaurant, uuid.UUID(rid))
                assert r is not None
                await set_tenant(s, r.tenant_id)
                assert await s.scalar(select(func.count()).select_from(PosOrderLink)) == 0
            assert ctx.fake.count("POST", CREATE) == 0
        else:
            link, operations, _ = await load_link(rid, order_id)
            assert link.status == PosCreateStatus.CREATED and link.verified_at is not None
            assert link.print_status == PosPrintStatus.NOT_REQUESTED and len(operations) == 1
            assert ctx.fake.count("POST", PRINT) == 0


async def test_owner_can_switch_automatic_printing_off() -> None:
    async with clover_app() as ctx:
        rid, order_id = await _routed_order(ctx, auto_print=False)
        await ctx.work(3)
        link, _, _ = await load_link(rid, order_id)
        assert link.verified_at is not None and link.print_status == PosPrintStatus.NOT_REQUESTED
        assert ctx.fake.count("POST", PRINT) == 0


# --- Verification holds ------------------------------------------------------------------------


async def test_price_change_after_confirmation_sends_nothing_to_clover() -> None:
    async with clover_app() as ctx:
        rid, order_id = await _routed_order(ctx)
        ctx.fake.items[0]["price"] += 100  # the owner raised a price after the customer confirmed
        await ctx.work(3)
        ctx.advance(hours=1)
        await ctx.work(3)

        link, operations, _ = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.FAILED and link.action_required_reason == "PRICE_CHANGED"
        assert operations[0].status == PosOperationStatus.FAILED and len(operations) == 1
        assert ctx.fake.count("POST", CREATE) == 0 and not ctx.fake.orders
        assert await _events(rid, order_id) == ["PRICE_CHANGED"]


async def test_quote_outage_before_create_delays_the_order_without_sending_it() -> None:
    async with clover_app() as ctx:
        rid, order_id = await _routed_order(ctx)
        ctx.fake.script("POST", "atomic_order/checkouts", *[httpx.Response(503)] * 3)
        await ctx.work(1)
        link, operations, _ = await load_link(rid, order_id)
        # Only a quote was asked for, so this is a plain retry and not an unknown outcome.
        assert link.status == PosCreateStatus.QUEUED and operations[0].status == PosOperationStatus.QUEUED
        assert ctx.fake.count("POST", CREATE) == 0
        ctx.advance(seconds=11)
        await ctx.work(1)
        link, _, _ = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.CREATED and ctx.fake.count("POST", CREATE) == 1


async def test_total_mismatch_holds_the_order_and_never_prints() -> None:
    # Quoting is off, so the customer was shown the restaurant's configured 8.25% tax while
    # Clover charges 10%: the order Clover created is not the order that was confirmed.
    async with clover_app(FakeClover(tax_bps=1000), clover_quote_enabled=False) as ctx:
        rid, order_id = await _routed_order(ctx)
        await ctx.work(3)
        ctx.advance(minutes=30)
        await ctx.work(3)

        link, operations, order = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.CREATED and link.verified_at is None
        assert link.action_required_reason == "TOTAL_MISMATCH"
        assert link.provider_total_minor != order.total_minor and link.print_status == PosPrintStatus.NOT_REQUESTED
        assert len(operations) == 1 and ctx.fake.count("POST", PRINT) == 0
        assert await _events(rid, order_id) == ["TOTAL_MISMATCH"]  # one alert, not one per pass


@pytest.mark.parametrize(
    ("attribute", "value", "reason"),
    [
        ("created_state", None, "ORDER_HIDDEN"),  # Clover: an order without a state is not shown on the device
        ("created_payment_state", "PAID", "UNEXPECTED_PAYMENT_STATE"),  # Pingora takes no payment
        ("refuse_nested_expand", True, "MODIFIERS_UNVERIFIED"),
    ],
)
async def test_unverifiable_orders_are_held(attribute: str, value: object, reason: str) -> None:
    fake = FakeClover()
    fake.include_modifications = False  # expand=lineItems alone does not say which modifiers a line has
    setattr(fake, attribute, value)
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        await ctx.work(3)
        link, _, _ = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.CREATED and link.verified_at is None
        assert link.action_required_reason == reason and fake.count("POST", PRINT) == 0


async def test_modifiers_are_read_with_the_nested_expansion_when_missing() -> None:
    fake = FakeClover()
    fake.include_modifications = False
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        await ctx.work(1)
        link, _, _ = await load_link(rid, order_id)
        assert link.verified_at is not None and link.action_required_reason is None
        assert fake.count("GET", f"orders/{link.provider_order_id}") == 2  # plain, then nested


# --- Uncertain creates: never sent twice -------------------------------------------------------


async def test_lost_create_answer_is_recovered_by_marker_not_resent() -> None:
    fake = FakeClover()
    fake.auto_mark_printed = True
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        fake.script("POST", CREATE, "lost")  # Clover creates the order; the answer never arrives

        await ctx.work(3)
        link, operations, _ = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.UNKNOWN_OUTCOME and link.provider_order_id is None
        assert operations[0].status == PosOperationStatus.UNKNOWN_OUTCOME
        assert operations[0].last_error_code == "NETWORK_TIMEOUT"
        assert fake.count("POST", CREATE) == 1 and fake.count("POST", PRINT) == 0

        ctx.advance(seconds=6)
        await ctx.work(3)
        ctx.advance(seconds=6)
        await ctx.work(2)
        link, operations, _ = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.CREATED and link.provider_order_id in fake.orders
        assert link.verified_at is not None and link.print_status == PosPrintStatus.CONFIRMED
        assert operations[0].status == PosOperationStatus.SUCCEEDED
        assert fake.count("POST", CREATE) == 1 and len(fake.orders) == 1  # one order in Clover, ever
        assert "order_recovered" in await _audit(rid, order_id)


async def test_unknown_create_that_is_never_found_goes_to_a_person_not_back_to_clover() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        fake.script("POST", CREATE, httpx.Response(502, text="bad gateway"))

        await ctx.work(1)
        for _ in range(pos_orders_service.UNKNOWN_CREATE_GIVE_UP + 1):
            ctx.advance(minutes=20)
            await ctx.work(1)

        link, operations, _ = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.UNKNOWN_OUTCOME and link.next_reconcile_at is None
        assert link.action_required_reason == "CREATE_OUTCOME_UNKNOWN"
        assert operations[0].last_http_status == 502
        assert fake.count("POST", CREATE) == 1 and await _events(rid, order_id) == ["CREATE_OUTCOME_UNKNOWN"]

        base = f"/v1/restaurants/{rid}/orders/{order_id}/pos"
        # Sending again needs a person to say they looked in Clover first.
        body = {"resolution": "requeue", "reason": "checked Clover, not there"}
        unconfirmed = await ctx.client.post(f"{base}/resolve", headers=ADMIN_HEADERS, json=body)
        assert unconfirmed.status_code == 422 and fake.count("POST", CREATE) == 1
        confirmed = await ctx.client.post(
            f"{base}/resolve", headers=ADMIN_HEADERS, json={**body, "confirm_not_in_pos": True}
        )
        assert confirmed.status_code == 200 and confirmed.json()["status"] == "queued"
        await ctx.work(1)
        link, _, _ = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.CREATED and link.verified_at is not None
        assert fake.count("POST", CREATE) == 2 and len(fake.orders) == 1
        assert "resolved_requeue" in await _audit(rid, order_id)


async def test_person_can_attach_the_clover_order_they_found() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        fake.script("POST", CREATE, "lost")
        await ctx.work(1)
        found = next(iter(fake.orders))
        fake.orders[found]["title"] = "retitled at the register"  # so the marker search cannot find it
        for _ in range(pos_orders_service.UNKNOWN_CREATE_GIVE_UP + 1):
            ctx.advance(minutes=20)
            await ctx.work(1)
        link, _, _ = await load_link(rid, order_id)
        assert link.action_required_reason == "CREATE_OUTCOME_UNKNOWN"

        base = f"/v1/restaurants/{rid}/orders/{order_id}/pos"
        body = {"resolution": "attach", "reason": "found it in Clover Orders"}
        unknown = await ctx.client.post(
            f"{base}/resolve", headers=ADMIN_HEADERS, json={**body, "provider_order_id": "NOPE"}
        )
        assert unknown.status_code == 404
        attached = await ctx.client.post(
            f"{base}/resolve", headers=ADMIN_HEADERS, json={**body, "provider_order_id": found}
        )
        assert attached.status_code == 200, attached.text
        await ctx.work(1)
        link, _, _ = await load_link(rid, order_id)
        assert link.provider_order_id == found and link.status == PosCreateStatus.CREATED
        assert link.verified_at is not None and fake.count("POST", CREATE) == 1


async def test_two_orders_with_the_same_marker_are_never_guessed_between() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        fake.script("POST", CREATE, "lost")
        await ctx.work(1)
        original = next(iter(fake.orders.values()))
        fake.orders["DUPLICATE0001"] = {**original, "id": "DUPLICATE0001"}
        ctx.advance(seconds=6)
        await ctx.work(1)
        link, _, _ = await load_link(rid, order_id)
        assert link.provider_order_id is None and link.action_required_reason == "MULTIPLE_PROVIDER_ORDERS"
        assert fake.count("POST", CREATE) == 1 and fake.count("POST", PRINT) == 0


async def test_interrupted_create_is_treated_as_unknown_and_not_sent_again() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        link, operations, _ = await load_link(rid, order_id)
        # The process died after the durable "about to send" mark, before any answer.
        async with get_sessionmaker()() as s:
            await set_tenant(s, link.tenant_id)
            await s.execute(
                update(PosOperation)
                .where(PosOperation.id == operations[0].id)
                .values(
                    status=PosOperationStatus.IN_FLIGHT,
                    attempt_count=1,
                    lease_expires_at=datetime.now(UTC) - timedelta(seconds=1),
                )
            )
            await s.execute(
                update(PosOrderLink).where(PosOrderLink.id == link.id).values(status=PosCreateStatus.SENDING)
            )
            await s.commit()

        await ctx.work(2)
        link, operations, _ = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.UNKNOWN_OUTCOME
        assert operations[0].status == PosOperationStatus.UNKNOWN_OUTCOME
        assert operations[0].last_error_code == "INTERRUPTED" and fake.count("POST", CREATE) == 0


# --- Definite failures -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "refusal",
    [httpx.Response(429, headers={"retry-after": "7"}, json={"message": "Too Many Requests"}), httpx.ConnectError("x")],
)
async def test_throttled_or_unsent_create_is_queued_again(refusal: object) -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        fake.script("POST", CREATE, refusal)
        await ctx.work(2)
        link, operations, _ = await load_link(rid, order_id)
        # Clover said no (or was never reached): certainly not created, so trying again is safe.
        assert link.status == PosCreateStatus.QUEUED and operations[0].status == PosOperationStatus.QUEUED
        assert operations[0].attempt_count == 1 and fake.count("POST", CREATE) == 1 and not fake.orders

        ctx.advance(seconds=11)
        await ctx.work(1)
        link, operations, _ = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.CREATED and operations[0].attempt_count == 2
        assert fake.count("POST", CREATE) == 2 and len(fake.orders) == 1


async def test_refused_create_fails_for_good_and_alerts_staff() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        _, rid = await new_restaurant(ctx.client)
        number, staff = new_number(), "1512555" + new_wa_id()[-7:]
        channel = await ctx.client.post(
            f"/v1/restaurants/{rid}/channels", headers=ADMIN_HEADERS, json={"external_id": f"+{number}"}
        )
        assert channel.status_code == 201, channel.text
        patched = await ctx.client.patch(
            f"/v1/restaurants/{rid}", headers=ADMIN_HEADERS, json={"settings": {"staff_alert_whatsapp": [f"+{staff}"]}}
        )
        assert patched.status_code == 200
        await connect(ctx, rid)
        order_id = await place_order(rid)
        fake.script("POST", CREATE, httpx.Response(400, json={"message": "Item is out of stock"}))

        await ctx.work(1)
        ctx.advance(hours=1)
        await ctx.work(2)
        link, operations, order = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.FAILED and link.action_required_reason == "REJECTED"
        assert operations[0].status == PosOperationStatus.FAILED and operations[0].last_http_status == 400
        assert fake.count("POST", CREATE) == 1  # a refusal is not retried

        ctx.sender.sent.clear()
        await ctx.app.state.outbox_relay.drain()
        alerts = [message.text for to, message in ctx.sender.sent if to == staff and "CHECK ORDER" in message.text]
        assert len(alerts) == 1 and f"#{order.order_number}" in alerts[0] and "REJECTED" in alerts[0]
        assert "out of stock" not in alerts[0]  # Clover's own text is never forwarded


async def test_order_cancelled_before_sending_never_reaches_clover() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        _, _, order = await load_link(rid, order_id)
        cancelled = await ctx.client.post(
            f"/v1/restaurants/{rid}/orders/{order_id}/transitions",
            headers=ADMIN_HEADERS,
            json={"to": "cancelled", "version": order.version, "reason": "customer called"},
        )
        assert cancelled.status_code == 200, cancelled.text
        await ctx.work(2)
        link, operations, _ = await load_link(rid, order_id)
        assert link.status == PosCreateStatus.CANCELLED and operations[0].status == PosOperationStatus.CANCELLED
        assert fake.count("POST", CREATE) == 0


async def test_unusable_credentials_pause_the_order_until_reauthorized() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        fake.access_tokens.clear()  # the test token stops working; there is no refresh token for it
        await ctx.work(2)
        link, operations, _ = await load_link(rid, order_id)
        connection = await load_connection(rid)
        assert connection.status == "reauth_required" and connection.last_error_code == "TOKEN_REJECTED"
        # Refused before anything was created: the order waits, it is not lost and not unknown.
        assert link.status == PosCreateStatus.QUEUED and operations[0].status == PosOperationStatus.QUEUED
        assert link.action_required_reason == "REAUTH_REQUIRED" and not fake.orders
        assert await _events(rid, order_id) == ["REAUTH_REQUIRED"]


# --- Printing ----------------------------------------------------------------------------------


async def test_lost_print_answer_is_never_fired_again() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        fake.script("POST", PRINT, "lost")
        await ctx.work(2)
        link, operations, _ = await load_link(rid, order_id)
        assert link.print_status == PosPrintStatus.UNKNOWN_OUTCOME
        assert operations[1].status == PosOperationStatus.UNKNOWN_OUTCOME and fake.count("POST", PRINT) == 1

        ctx.advance(seconds=6)
        await ctx.work(2)
        link, _, _ = await load_link(rid, order_id)
        assert link.print_status == PosPrintStatus.UNKNOWN_OUTCOME and fake.count("POST", PRINT) == 1

        fake.mark_printed(link.provider_order_id)  # the ticket did come out
        ctx.advance(minutes=1)
        await ctx.work(2)
        link, _, _ = await load_link(rid, order_id)
        assert link.print_status == PosPrintStatus.CONFIRMED and fake.count("POST", PRINT) == 1


async def test_unconfirmed_print_expires_alerts_and_can_be_reprinted_by_a_person() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        await ctx.work(2)
        link, _, _ = await load_link(rid, order_id)
        event_id = next(iter(fake.print_events))
        del fake.print_events[event_id]  # Clover discards the event; that alone proves nothing

        ctx.advance(minutes=10)
        await ctx.work(1)
        link, _, _ = await load_link(rid, order_id)
        assert link.print_status == PosPrintStatus.ACCEPTED and link.action_required_reason is None

        ctx.advance(hours=1)
        await ctx.work(2)
        link, _, _ = await load_link(rid, order_id)
        assert link.print_status == PosPrintStatus.EXPIRED_UNCONFIRMED
        assert link.action_required_reason == "PRINT_UNCONFIRMED" and fake.count("POST", PRINT) == 1
        assert await _events(rid, order_id) == ["PRINT_UNCONFIRMED"]

        base = f"/v1/restaurants/{rid}/orders/{order_id}/pos"
        no_reason = await ctx.client.post(f"{base}/reprint", headers=ADMIN_HEADERS, json={})
        assert no_reason.status_code == 422 and fake.count("POST", PRINT) == 1
        reprint = await ctx.client.post(
            f"{base}/reprint", headers=ADMIN_HEADERS, json={"reason": "printer was out of paper"}
        )
        assert reprint.status_code == 200, reprint.text
        again = await ctx.client.post(f"{base}/reprint", headers=ADMIN_HEADERS, json={"reason": "double click"})
        assert again.status_code == 409 and again.json()["detail"]["error"] == "PRINT_IN_PROGRESS"
        fake.auto_mark_printed = True
        await ctx.work(1)
        ctx.advance(seconds=6)
        await ctx.work(1)
        link, operations, _ = await load_link(rid, order_id)
        assert fake.count("POST", PRINT) == 2 and link.print_status == PosPrintStatus.CONFIRMED
        assert link.action_required_reason is None
        manual = operations[-1]
        assert manual.kind == "manual" and manual.actor == "platform" and manual.reason == "printer was out of paper"
        assert "reprint_requested" in await _audit(rid, order_id)


async def test_failed_print_event_alerts_staff() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        await ctx.work(2)
        next(iter(fake.print_events.values()))["state"] = "FAILED"
        ctx.advance(seconds=6)
        await ctx.work(2)
        link, _, _ = await load_link(rid, order_id)
        assert link.print_status == PosPrintStatus.FAILED and link.action_required_reason == "PRINT_FAILED"
        assert fake.count("POST", PRINT) == 1


@pytest.mark.parametrize(("only_first", "expected"), [(False, "confirmed"), (True, "unknown_outcome")])
async def test_ticket_clover_already_printed_is_not_fired_again(only_first: bool, expected: str) -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        await ctx.work(1)  # created and verified; the print is queued
        link, _, _ = await load_link(rid, order_id)
        fake.mark_printed(link.provider_order_id, only_first=only_first)  # staff fired it at the register
        await ctx.work(2)
        link, _, _ = await load_link(rid, order_id)
        assert link.print_status == expected and fake.count("POST", PRINT) == 0
        assert link.action_required_reason == ("PARTIAL_PRINT" if only_first else None)


# --- The cart ----------------------------------------------------------------------------------


async def _quote(rid: str, lines: list[tuple[str, int, list[str]]]) -> tuple[cart_service.CartQuote, str]:
    async with get_sessionmaker()() as s:
        r = await s.get(Restaurant, uuid.UUID(rid))
        assert r is not None
        await set_tenant(s, r.tenant_id)
        restaurant = await catalog.get_restaurant(s, r.id)
        customer = await conversations.upsert_customer(s, r.tenant_id, wa_id=new_wa_id(), name="Sam")
        conv = await conversations.get_or_open_conversation(
            s, tenant_id=r.tenant_id, restaurant_id=r.id, customer=customer, channel="whatsapp", channel_account_id=None
        )
        cart = await cart_service.get_or_create_cart(s, conv)
        for name, quantity, options in lines:
            await cart_service.add_item(s, restaurant, cart, item_ref=name, quantity=quantity, options=options)
        quote = await cart_service.quote(s, restaurant, cart)
        return quote, quote.summary_text(restaurant)


async def test_quote_uses_clovers_total_and_fails_closed() -> None:
    fake = FakeClover(tax_bps=1000)  # Clover's tax differs from the restaurant's configured 8.25%
    async with clover_app(fake) as ctx:
        _, rid = await new_restaurant(ctx.client)
        await connect(ctx, rid)
        lines = [("Classic Burger", 1, ["Well done", "Cheese"]), ("Fries", 2, [])]

        quote, text = await _quote(rid, lines)
        assert quote.issues == [] and quote.subtotal_minor == 1300 + 900
        assert quote.tax_source == "pos" and quote.tax_minor == 220 and quote.total_minor == 2420
        assert "Tax: $2.20" in text and "8.25" not in text

        # Clover cannot price the cart: no total is shown and nothing can be ordered.
        fake.script("POST", "atomic_order/checkouts", *[httpx.Response(503)] * 3)
        other, _ = await _quote(rid, [("Iced Tea", 3, [])])
        assert other.issues == ["We can't confirm prices with the restaurant's system right now"]


async def test_quote_falls_back_to_local_tax_only_when_quoting_is_switched_off() -> None:
    async with clover_app(clover_quote_enabled=False) as ctx:
        _, rid = await new_restaurant(ctx.client)
        await connect(ctx, rid)
        quote, _ = await _quote(rid, [("Fries", 2, [])])
        assert quote.issues == [] and quote.tax_source == "rate" and quote.tax_minor == 74
        assert ctx.fake.count("POST", "atomic_order/checkouts") == 0


async def test_item_clover_does_not_know_cannot_be_ordered() -> None:
    async with clover_app() as ctx:
        _, rid = await new_restaurant(ctx.client)
        await connect(ctx, rid)
        menus = (await ctx.client.get(f"/v1/restaurants/{rid}/menu", headers=ADMIN_HEADERS)).json()
        category_id = menus[0]["categories"][0]["id"]
        created = await ctx.client.post(
            f"/v1/restaurants/{rid}/items",
            headers=ADMIN_HEADERS,
            json={"category_id": category_id, "code": "X01", "name": "Chef Special", "price_minor": 999},
        )
        assert created.status_code == 201, created.text
        quote, _ = await _quote(rid, [("Chef Special", 1, [])])
        assert quote.issues and "can't be ordered through chat" in quote.issues[0]


# --- Webhooks ----------------------------------------------------------------------------------


async def test_order_webhook_schedules_a_fresh_read_and_nothing_else() -> None:
    fake = FakeClover()
    async with clover_app(fake) as ctx:
        rid, order_id = await _routed_order(ctx)
        await ctx.work(2)
        link, _, _ = await load_link(rid, order_id)
        assert link.print_status == PosPrintStatus.ACCEPTED
        fake.mark_printed(link.provider_order_id)

        body = {
            "appId": "SYNTHAPPID0001",
            "merchants": {
                fake.merchant_id: [
                    {"objectId": f"O:{link.provider_order_id}", "type": "UPDATE", "ts": 1_800_000_000_000},
                    {"objectId": "O:SOMEONEELSES1", "type": "CREATE", "ts": 1_800_000_000_000},  # an in-store order
                ],
                "UNKNOWNMERCHANT": [{"objectId": "O:WHATEVER00001", "type": "UPDATE", "ts": 1_800_000_000_000}],
            },
        }
        unsigned = await ctx.client.post("/v1/webhooks/clover", json=body)
        wrong = await ctx.client.post("/v1/webhooks/clover", json=body, headers={"X-Clover-Auth": "guess"})
        assert unsigned.status_code == 401 and wrong.status_code == 401
        for _ in range(2):  # a repeated delivery changes nothing more
            ok = await ctx.client.post("/v1/webhooks/clover", json=body, headers={"X-Clover-Auth": WEBHOOK_AUTH})
            assert ok.status_code == 200, ok.text

        requests_before = len(fake.requests)
        await ctx.work(1)  # no clock advance needed: the webhook made the read due now
        link, _, _ = await load_link(rid, order_id)
        assert link.print_status == PosPrintStatus.CONFIRMED
        assert all(m == "GET" for m, _ in fake.requests[requests_before:])
