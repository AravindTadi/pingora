"""The order state machine. Pure data and functions: no I/O, easy to test and reason about.

    placed -> confirmed -> preparing -> ready -> completed
       |          |
       |          +--> cancelled
       +--> rejected / cancelled

The kitchen (staff) drives every step after ``placed``. A customer may cancel, through the
AI, only before the kitchen starts preparing. ``completed``, ``rejected`` and ``cancelled``
are terminal.
"""

from __future__ import annotations

from app.models import Actor, OrderStatus

S = OrderStatus

# to_status -> from_statuses allowed, and which actors may trigger it
TRANSITIONS: dict[tuple[OrderStatus, OrderStatus], frozenset[Actor]] = {
    (S.PLACED, S.CONFIRMED): frozenset({Actor.STAFF}),
    (S.PLACED, S.REJECTED): frozenset({Actor.STAFF, Actor.SYSTEM}),
    (S.PLACED, S.CANCELLED): frozenset({Actor.CUSTOMER, Actor.AI, Actor.STAFF}),
    (S.CONFIRMED, S.PREPARING): frozenset({Actor.STAFF, Actor.SYSTEM}),
    (S.CONFIRMED, S.CANCELLED): frozenset({Actor.CUSTOMER, Actor.AI, Actor.STAFF}),
    (S.CONFIRMED, S.READY): frozenset({Actor.STAFF}),  # small kitchens skip "preparing"
    (S.PREPARING, S.READY): frozenset({Actor.STAFF}),
    (S.PREPARING, S.CANCELLED): frozenset({Actor.STAFF}),
    (S.READY, S.COMPLETED): frozenset({Actor.STAFF, Actor.SYSTEM}),
}

TERMINAL = frozenset({S.COMPLETED, S.REJECTED, S.CANCELLED})
ACTIVE = frozenset({S.PLACED, S.CONFIRMED, S.PREPARING, S.READY})
CUSTOMER_CANCELLABLE = frozenset(
    frm for (frm, to), actors in TRANSITIONS.items() if to == S.CANCELLED and Actor.CUSTOMER in actors
)


def can_transition(current: str, target: str, actor: str) -> bool:
    try:
        key = (OrderStatus(current), OrderStatus(target))
        return Actor(actor) in TRANSITIONS.get(key, frozenset())
    except ValueError:
        return False


def allowed_targets(current: str, actor: str) -> list[OrderStatus]:
    return [to for (frm, to), actors in TRANSITIONS.items() if frm == current and Actor(actor) in actors]


# Customer-facing status lines. Templated text, not LLM output: exact and free.
CUSTOMER_STATUS_TEXT: dict[OrderStatus, str] = {
    S.PLACED: "Order #{number} is in! We'll message you as soon as the kitchen accepts it.",
    S.CONFIRMED: "Good news: order #{number} is confirmed and will be ready around {eta}.",
    S.PREPARING: "Order #{number} is being prepared now.",
    S.READY: "Order #{number} is ready for pickup! Please pay at the counter. See you soon.",
    S.COMPLETED: "Thanks for picking up order #{number}. Enjoy your meal!",
    S.REJECTED: "Sorry, we couldn't take order #{number}{reason}. Reply here if you'd like to order something else.",
    S.CANCELLED: "Order #{number} has been cancelled{reason}.",
}

STATUS_DESCRIPTIONS: dict[OrderStatus, str] = {
    S.PLACED: "waiting for the restaurant to accept it",
    S.CONFIRMED: "accepted by the kitchen",
    S.PREPARING: "being prepared",
    S.READY: "ready for pickup",
    S.COMPLETED: "picked up",
    S.REJECTED: "rejected by the restaurant",
    S.CANCELLED: "cancelled",
}
