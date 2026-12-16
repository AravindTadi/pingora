"""Seed a sample American casual-dining restaurant: tenant, restaurant, hours, WhatsApp
channel account and a full menu with options.

    python -m scripts.seed            # create if missing
    python -m scripts.seed --reset    # delete the sample tenant first, then recreate

Runs with DATABASE_ADMIN_URL (the privileged role), because it creates the tenant before
any tenant context exists. "Maple Street Grill" is fictional.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from datetime import time
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings, get_settings
from app.db.session import create_engine
from app.integrations.twilio.addresses import sender_digits
from app.models import (
    ChannelAccount,
    Menu,
    MenuCategory,
    MenuItem,
    MenuItemOption,
    MenuItemOptionGroup,
    OperatingHours,
    Restaurant,
    Tenant,
)

SLUG = "maple-street-grill"
# Twilio's shared WhatsApp Sandbox number, used until the restaurant has its own sender.
TWILIO_SANDBOX_NUMBER = "whatsapp:+14155238886"
META_PLACEHOLDER_ID = "000000000000000"

# Reusable option groups ----------------------------------------------------------------------
DONENESS = ("Doneness", 1, 1, [("Medium Rare", 0), ("Medium", 0, True), ("Medium Well", 0), ("Well Done", 0)])
STEAK_DONENESS = (
    "Doneness",
    1,
    1,
    [("Rare", 0), ("Medium Rare", 0, True), ("Medium", 0), ("Medium Well", 0), ("Well Done", 0)],
)
BURGER_SIDE = (
    "Side",
    1,
    1,
    [("Fries", 0, True), ("Sweet Potato Fries", 150), ("Onion Rings", 200), ("Side Salad", 100), ("Coleslaw", 0)],
)
ENTREE_SIDES = (
    "Choose 2 sides",
    2,
    2,
    [
        ("Mashed Potatoes", 0),
        ("Mac & Cheese", 0),
        ("Seasonal Vegetables", 0),
        ("Fries", 0),
        ("Coleslaw", 0),
        ("Baked Potato", 0),
    ],
)
BURGER_ADDONS = (
    "Add-ons",
    0,
    5,
    [
        ("Bacon", 250),
        ("Avocado", 200),
        ("Fried Egg", 150),
        ("Extra Patty", 450),
        ("Jalapeños", 75),
        ("Sautéed Mushrooms", 125),
    ],
)
CHEESE = ("Cheese", 0, 1, [("American", 0), ("Cheddar", 0), ("Pepper Jack", 0), ("Swiss", 0), ("Blue Cheese", 100)])
WING_SAUCE = (
    "Sauce",
    1,
    1,
    [("Buffalo", 0, True), ("Honey BBQ", 0), ("Garlic Parmesan", 0), ("Nashville Hot", 0), ("Lemon Pepper Dry Rub", 0)],
)
WING_SIZE = ("Size", 1, 1, [("8 wings", 0, True), ("12 wings", 600), ("20 wings", 1500)])
DIP = ("Dip", 1, 1, [("Ranch", 0, True), ("Blue Cheese", 0)])
DRESSING = (
    "Dressing",
    1,
    1,
    [("Ranch", 0, True), ("Caesar", 0), ("Balsamic Vinaigrette", 0), ("Honey Mustard", 0), ("Blue Cheese", 0)],
)
SALAD_PROTEIN = ("Add protein", 0, 1, [("Grilled Chicken", 500), ("Grilled Shrimp", 700), ("Salmon", 900)])
SOFT_DRINK = ("Drink", 1, 1, [("Coke", 0, True), ("Diet Coke", 0), ("Sprite", 0), ("Dr Pepper", 0), ("Root Beer", 0)])
DRINK_SIZE = ("Size", 1, 1, [("Regular", 0, True), ("Large", 100)])
TEA = ("Sweetened?", 1, 1, [("Sweet", 0, True), ("Unsweet", 0)])
SHAKE_FLAVOR = ("Flavor", 1, 1, [("Vanilla", 0, True), ("Chocolate", 0), ("Strawberry", 0), ("Oreo", 50)])
A_LA_MODE = ("Make it à la mode", 0, 1, [("Add vanilla ice cream", 200)])
PASTA_PROTEIN = ("Protein", 1, 1, [("Grilled Chicken", 0, True), ("Blackened Shrimp", 300), ("No protein", -400)])

MENU: list[dict[str, Any]] = [
    {
        "category": "Starters",
        "items": [
            dict(
                code="A01",
                name="Classic Wings",
                price=1399,
                desc="Crispy bone-in wings tossed in your choice of sauce, with celery and carrots.",
                tags=["gluten-free"],
                allergens=["milk"],
                cal=980,
                groups=[WING_SIZE, WING_SAUCE, DIP],
            ),
            dict(
                code="A02",
                name="Loaded Potato Skins",
                price=1099,
                desc="Six skins with cheddar, bacon, sour cream and scallions.",
                tags=["gluten-free"],
                allergens=["milk"],
                cal=870,
            ),
            dict(
                code="A03",
                name="Spinach Artichoke Dip",
                price=1199,
                desc="Warm, cheesy dip served with tortilla chips and salsa.",
                tags=["vegetarian"],
                allergens=["milk"],
                cal=1100,
            ),
            dict(
                code="A04",
                name="Fried Pickles",
                price=899,
                desc="Crispy dill pickle chips with chipotle ranch.",
                tags=["vegetarian"],
                allergens=["wheat", "egg", "milk"],
                cal=640,
            ),
            dict(
                code="A05",
                name="Mozzarella Sticks",
                price=999,
                desc="Six hand-breaded sticks with marinara.",
                tags=["vegetarian"],
                allergens=["wheat", "milk", "egg"],
                cal=820,
            ),
            dict(
                code="A06",
                name="Southwest Egg Rolls",
                price=1149,
                desc="Chicken, black beans, corn, peppers and pepper jack with avocado ranch.",
                tags=["spicy"],
                allergens=["wheat", "milk", "egg"],
                cal=930,
            ),
        ],
    },
    {
        "category": "Burgers",
        "items": [
            dict(
                code="B01",
                name="Classic Cheeseburger",
                price=1449,
                desc="Half-pound Angus patty, American cheese, lettuce, tomato, onion, pickles "
                "and house sauce on a brioche bun.",
                tags=[],
                allergens=["wheat", "milk", "egg", "sesame"],
                cal=1150,
                groups=[DONENESS, BURGER_SIDE, BURGER_ADDONS],
            ),
            dict(
                code="B02",
                name="Bacon BBQ Burger",
                price=1599,
                desc="Angus patty, cheddar, thick-cut bacon, crispy onion straws and smoky BBQ sauce.",
                tags=[],
                allergens=["wheat", "milk", "egg"],
                cal=1380,
                groups=[DONENESS, BURGER_SIDE, BURGER_ADDONS],
            ),
            dict(
                code="B03",
                name="Mushroom Swiss Burger",
                price=1549,
                desc="Angus patty, sautéed mushrooms, Swiss and garlic aioli.",
                tags=[],
                allergens=["wheat", "milk", "egg"],
                cal=1210,
                groups=[DONENESS, BURGER_SIDE, BURGER_ADDONS],
            ),
            dict(
                code="B04",
                name="Jalapeño Smokehouse Burger",
                price=1599,
                desc="Pepper jack, fresh and fried jalapeños, bacon and chipotle mayo.",
                tags=["spicy"],
                allergens=["wheat", "milk", "egg"],
                cal=1320,
                groups=[DONENESS, BURGER_SIDE, BURGER_ADDONS],
            ),
            dict(
                code="B05",
                name="Black Bean Veggie Burger",
                price=1399,
                desc="House black bean and quinoa patty, avocado, pico de gallo, chipotle mayo.",
                tags=["vegetarian"],
                allergens=["wheat", "egg"],
                cal=890,
                groups=[BURGER_SIDE, CHEESE],
            ),
        ],
    },
    {
        "category": "Sandwiches",
        "items": [
            dict(
                code="S01",
                name="Crispy Chicken Sandwich",
                price=1399,
                desc="Buttermilk-fried chicken breast, pickles, slaw and spicy mayo on brioche.",
                tags=[],
                allergens=["wheat", "milk", "egg"],
                cal=1050,
                groups=[BURGER_SIDE],
            ),
            dict(
                code="S02",
                name="Philly Cheesesteak",
                price=1499,
                desc="Shaved ribeye, peppers, onions and provolone on a toasted hoagie.",
                tags=[],
                allergens=["wheat", "milk"],
                cal=1120,
                groups=[BURGER_SIDE],
            ),
            dict(
                code="S03",
                name="Turkey Club",
                price=1349,
                desc="Roasted turkey, bacon, lettuce, tomato and mayo on toasted sourdough.",
                tags=[],
                allergens=["wheat", "egg"],
                cal=860,
                groups=[BURGER_SIDE],
            ),
        ],
    },
    {
        "category": "Entrées",
        "items": [
            dict(
                code="M01",
                name="12 oz Ribeye",
                price=2899,
                desc="Hand-cut ribeye, char-grilled with garlic herb butter.",
                tags=["gluten-free"],
                allergens=["milk"],
                cal=1240,
                groups=[STEAK_DONENESS, ENTREE_SIDES],
            ),
            dict(
                code="M02",
                name="Half Rack Baby Back Ribs",
                price=2199,
                desc="Slow-smoked ribs glazed with house BBQ sauce.",
                tags=["gluten-free"],
                allergens=[],
                cal=1180,
                groups=[ENTREE_SIDES],
            ),
            dict(
                code="M03",
                name="Chicken Tenders Platter",
                price=1599,
                desc="Five hand-breaded tenders with honey mustard.",
                tags=[],
                allergens=["wheat", "milk", "egg"],
                cal=1240,
                groups=[ENTREE_SIDES],
            ),
            dict(
                code="M04",
                name="Grilled Atlantic Salmon",
                price=2299,
                desc="Lemon-dill salmon fillet with a light herb glaze.",
                tags=["gluten-free"],
                allergens=["fish", "milk"],
                cal=780,
                groups=[ENTREE_SIDES],
            ),
            dict(
                code="M05",
                name="Cajun Chicken Pasta",
                price=1899,
                desc="Penne in spicy Cajun cream sauce with peppers and parmesan.",
                tags=["spicy"],
                allergens=["wheat", "milk"],
                cal=1420,
                groups=[PASTA_PROTEIN],
            ),
            dict(
                code="M06",
                name="Country Fried Steak",
                price=1799,
                desc="Breaded sirloin with peppered cream gravy.",
                tags=[],
                allergens=["wheat", "milk", "egg"],
                cal=1530,
                groups=[ENTREE_SIDES],
            ),
        ],
    },
    {
        "category": "Salads",
        "items": [
            dict(
                code="L01",
                name="Grilled Chicken Caesar",
                price=1399,
                desc="Romaine, grilled chicken, parmesan, croutons, Caesar dressing.",
                tags=[],
                allergens=["wheat", "milk", "egg", "fish"],
                cal=720,
            ),
            dict(
                code="L02",
                name="Cobb Salad",
                price=1499,
                desc="Chicken, bacon, egg, avocado, tomato and blue cheese over greens.",
                tags=["gluten-free"],
                allergens=["milk", "egg"],
                cal=890,
                groups=[DRESSING],
            ),
            dict(
                code="L03",
                name="House Garden Salad",
                price=899,
                desc="Mixed greens, tomato, cucumber, red onion, cheddar and croutons.",
                tags=["vegetarian"],
                allergens=["wheat", "milk"],
                cal=380,
                groups=[DRESSING, SALAD_PROTEIN],
            ),
        ],
    },
    {
        "category": "Sides",
        "items": [
            dict(
                code="D01",
                name="Seasoned Fries",
                price=449,
                desc="Crispy fries with house seasoning.",
                tags=["vegan"],
                allergens=[],
                cal=420,
            ),
            dict(
                code="D02",
                name="Sweet Potato Fries",
                price=549,
                desc="With cinnamon honey butter.",
                tags=["vegetarian"],
                allergens=["milk"],
                cal=480,
            ),
            dict(
                code="D03",
                name="Onion Rings",
                price=599,
                desc="Beer-battered and golden.",
                tags=["vegetarian"],
                allergens=["wheat", "milk", "egg"],
                cal=560,
            ),
            dict(
                code="D04",
                name="Mac & Cheese",
                price=549,
                desc="Three-cheese, baked with a crispy top.",
                tags=["vegetarian"],
                allergens=["wheat", "milk"],
                cal=610,
            ),
            dict(
                code="D05",
                name="Coleslaw",
                price=349,
                desc="Creamy house slaw.",
                tags=["vegetarian", "gluten-free"],
                allergens=["egg"],
                cal=210,
            ),
            dict(
                code="D06",
                name="Mashed Potatoes & Gravy",
                price=449,
                desc="Red-skin mashed potatoes with brown gravy.",
                tags=[],
                allergens=["milk", "wheat"],
                cal=330,
            ),
        ],
    },
    {
        "category": "Desserts",
        "items": [
            dict(
                code="T01",
                name="Warm Chocolate Brownie",
                price=849,
                desc="Fudge brownie with chocolate sauce.",
                tags=["vegetarian"],
                allergens=["wheat", "milk", "egg"],
                cal=890,
                groups=[A_LA_MODE],
            ),
            dict(
                code="T02",
                name="New York Cheesecake",
                price=799,
                desc="Classic cheesecake with strawberry topping.",
                tags=["vegetarian"],
                allergens=["wheat", "milk", "egg"],
                cal=740,
            ),
            dict(
                code="T03",
                name="Apple Pie",
                price=749,
                desc="Homestyle apple pie with caramel drizzle.",
                tags=["vegetarian"],
                allergens=["wheat", "milk"],
                cal=620,
                groups=[A_LA_MODE],
            ),
        ],
    },
    {
        "category": "Drinks",
        "items": [
            dict(
                code="R01",
                name="Fountain Soda",
                price=299,
                desc="Free refills when dining in.",
                tags=["vegan"],
                allergens=[],
                groups=[SOFT_DRINK, DRINK_SIZE],
            ),
            dict(
                code="R02",
                name="Fresh Brewed Iced Tea",
                price=299,
                desc="Southern-style.",
                tags=["vegan"],
                allergens=[],
                groups=[TEA, DRINK_SIZE],
            ),
            dict(
                code="R03",
                name="Fresh Lemonade",
                price=399,
                desc="Made in-house.",
                tags=["vegan"],
                allergens=[],
                groups=[DRINK_SIZE],
            ),
            dict(
                code="R04",
                name="Hand-Spun Milkshake",
                price=649,
                desc="Made with real ice cream.",
                tags=["vegetarian"],
                allergens=["milk"],
                cal=780,
                groups=[SHAKE_FLAVOR],
            ),
            dict(code="R05", name="Bottled Water", price=199, desc="16.9 oz.", tags=["vegan"], allergens=[]),
        ],
    },
]

HOURS = [  # (day_of_week, opens, closes) Monday=0
    (0, time(11, 0), time(22, 0)),
    (1, time(11, 0), time(22, 0)),
    (2, time(11, 0), time(22, 0)),
    (3, time(11, 0), time(22, 0)),
    (4, time(11, 0), time(23, 0)),
    (5, time(10, 0), time(23, 0)),
    (6, time(10, 0), time(21, 0)),
]


def _group(tenant_id: Any, spec: tuple[Any, ...], sort: int) -> MenuItemOptionGroup:
    name, min_sel, max_sel, options = spec
    group = MenuItemOptionGroup(tenant_id=tenant_id, name=name, min_select=min_sel, max_select=max_sel, sort_order=sort)
    group.options = [
        MenuItemOption(
            tenant_id=tenant_id,
            name=opt[0],
            price_delta_minor=opt[1],
            is_default=len(opt) > 2 and bool(opt[2]),
            sort_order=i,
        )
        for i, opt in enumerate(options)
    ]
    return group


def channel_external_id(settings: Settings) -> str:
    """The WhatsApp sender the sample restaurant listens on, for the selected provider."""
    if settings.whatsapp_provider == "meta":
        return os.getenv("SEED_WHATSAPP_PHONE_NUMBER_ID") or META_PLACEHOLDER_ID
    configured = sender_digits(os.getenv("SEED_TWILIO_WHATSAPP_NUMBER") or "")
    return configured or sender_digits(TWILIO_SANDBOX_NUMBER)


async def seed(reset: bool = False) -> None:
    settings = get_settings()
    external_id = channel_external_id(settings)
    display_phone = os.getenv("SEED_WHATSAPP_DISPLAY_PHONE") or "+1 512-555-0142"
    engine = create_engine(settings, admin=True)
    sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    async with sessionmaker() as session:
        existing = await session.scalar(select(Restaurant).where(Restaurant.slug == SLUG))
        if existing and not reset:
            print(f"Sample restaurant already exists: {existing.id} (use --reset to recreate)")
            # Keep the restaurant reachable after a change of sender or provider, without a reset.
            connected = await session.scalar(
                select(ChannelAccount).where(
                    ChannelAccount.channel == "whatsapp", ChannelAccount.external_id == external_id
                )
            )
            if connected is None and external_id != META_PLACEHOLDER_ID:
                session.add(
                    ChannelAccount(
                        tenant_id=existing.tenant_id,
                        restaurant_id=existing.id,
                        channel="whatsapp",
                        external_id=external_id,
                        display_phone=display_phone,
                    )
                )
                await session.commit()
                print(f"Connected WhatsApp sender {external_id} ({settings.whatsapp_provider}) to it")
            await engine.dispose()
            return
        if existing:
            # The admin role bypasses RLS only if it is a superuser/BYPASSRLS; set the tenant to be safe.
            await session.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(existing.tenant_id)})
            tables = (
                "order_status_history",
                "order_item",
                '"order"',
                "outbox_event",
                "cart",
                "message",
                "conversation",
                "customer",
                "menu_item_option",
                "menu_item_option_group",
                "menu_item",
                "menu_category",
                "menu",
                "operating_hours",
                "channel_account",
                "api_key",
                "restaurant",
            )
            for table in tables:
                await session.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": existing.tenant_id})
            await session.execute(delete(Tenant).where(Tenant.id == existing.tenant_id))
            await session.commit()

        tenant = Tenant(name="Maple Street Hospitality", plan="mvp")
        session.add(tenant)
        await session.flush()
        await session.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant.id)})

        restaurant = Restaurant(
            tenant_id=tenant.id,
            name="Maple Street Grill",
            slug=SLUG,
            description="an American grill and bar serving burgers, wings, steaks and comfort food",
            phone="+1 512-555-0142",
            email="hello@maplestreetgrill.example",
            address_line1="2208 Maple Street",
            city="Austin",
            state="TX",
            postal_code="78704",
            country="US",
            timezone="America/Chicago",
            currency="USD",
            tax_rate_bps=825,  # Austin, TX combined sales tax 8.25%
            order_modes=["pickup"],
            prep_time_minutes=20,
            settings={
                "policies": [
                    "Pickup only; pay at the counter with cash or card.",
                    "Large orders (over $200) need 24 hours notice; ask them to call the restaurant.",
                    "We cannot guarantee any item is allergen-free; our kitchen handles wheat, milk, egg, "
                    "fish, soy and sesame.",
                ],
                "staff_alert_whatsapp": [n for n in os.getenv("SEED_STAFF_ALERT_WHATSAPP", "").split(",") if n],
                "whatsapp_templates": {"language": "en_US"},
            },
            ai_persona={"name": "Maple", "tone": "friendly, upbeat and efficient, like a great server"},
        )
        restaurant.hours = [
            OperatingHours(tenant_id=tenant.id, day_of_week=d, opens_at=o, closes_at=c) for d, o, c in HOURS
        ]
        session.add(restaurant)
        await session.flush()

        session.add(
            ChannelAccount(
                tenant_id=tenant.id,
                restaurant_id=restaurant.id,
                channel="whatsapp",
                external_id=external_id,
                display_phone=display_phone,
            )
        )

        menu = Menu(tenant_id=tenant.id, restaurant_id=restaurant.id, name="All Day Menu", sort_order=0)
        for c_index, cat in enumerate(MENU):
            category = MenuCategory(tenant_id=tenant.id, name=cat["category"], sort_order=c_index)
            for i_index, spec in enumerate(cat["items"]):
                item = MenuItem(
                    tenant_id=tenant.id,
                    restaurant_id=restaurant.id,
                    code=spec["code"],
                    name=spec["name"],
                    description=spec["desc"],
                    price_minor=spec["price"],
                    currency="USD",
                    tags=spec.get("tags", []),
                    allergens=spec.get("allergens", []),
                    calories=spec.get("cal"),
                    sort_order=i_index,
                )
                item.option_groups = [_group(tenant.id, g, n) for n, g in enumerate(spec.get("groups", []))]
                category.items.append(item)
            menu.categories.append(category)
        session.add(menu)
        await session.commit()

        count = sum(len(c["items"]) for c in MENU)
        print(f"Seeded tenant {tenant.id}")
        print(f"Seeded restaurant {restaurant.id} ({restaurant.name}) with {count} menu items")
    await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="Delete and recreate the sample restaurant")
    args = parser.parse_args()
    asyncio.run(seed(reset=args.reset))


if __name__ == "__main__":
    main()
