"""Starter catalog for LootBazaar: digital game/premium goods at 30% off.

Run automatically on first boot when ``SEED_CATALOG=1`` and the catalog is
empty, or manually any time with::

    python -m bot.seed

Idempotent: categories/products that already exist are kept as-is, and
stock is only added to products that have none yet. MRP is stored as the
product price; a 30% sale (``sale_percent``/``sale_until``) is applied on
top, so buyers see "30% less" and the shop can end the launch sale from
Admin → Goods → Manage discount.

MRP below is the ORIGINAL (official India) price, checked Dec 2026 — the
sale price is therefore genuinely 30% below what the buyer pays in the
official app/store:
- Robux bundles (India): 80 ₹89 / 400 ₹399 / 800 ₹799
- Free Fire in-app (India App Store): 100 diamonds ₹89 / 310 ₹269 / Weekly ₹169
- BGMI UC in-game (India): 60 ₹75 / 325 ₹380 / 660 ₹750
- Telegram Premium (India App Store ₹319/mo, ₹2,399/yr; 3M/6M = monthly x n)
- Discord Nitro (India App Store): Basic ₹289/mo, Nitro ₹889/mo, ₹8,900/yr
- Steam/Google Play codes: face value
Existing shops: ``python -m bot.seed --update-prices`` rewrites MRP+sale
for these products in place.

IMPORTANT: the seeded stock values are placeholders (``LB-...-REPLACE-..``).
Before selling for real, replace them with real codes in
Admin → Goods management → Add values (or delete the placeholder stock):
Robux/Nitro/Premium buyers receive whatever stock value is stored here.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select, exists, func as sa_func

from bot.database import Database
from bot.database.models.main import Categories, Goods, ItemValues, PromoCodes

logger = logging.getLogger(__name__)

SALE_PERCENT = Decimal("30")
SALE_DAYS = 365
STOCK_PER_PRODUCT = 10

# (category, [(product, MRP in PAY_CURRENCY, description, delivery_note)])
CATALOG: list[tuple[str, list[tuple[str, str, str, str]]]] = [
    ("🎮 Game Currency", [
        ("🤖 Robux 80", "89",
         "80 Robux for Roblox. Delivered as a code/link in this bot right after purchase.",
         "Send your Roblox username details as instructed after buying; admin delivers the Robux code."),
        ("🤖 Robux 400", "399",
         "400 Robux for Roblox — most popular pack. Delivered as a code/link in this bot right after purchase.",
         "Admin stocks a real Robux code/link per unit."),
        ("🤖 Robux 800", "799",
         "800 Robux for Roblox. Delivered as a code/link in this bot right after purchase.",
         "Admin stocks a real Robux code/link per unit."),
        ("🔥 Free Fire Diamonds 100", "89",
         "100 💎 Free Fire diamonds, topped up by UID. Delivered after purchase — share your UID with support if asked.",
         "Admin tops up 100 diamonds to the buyer's UID."),
        ("🔥 Free Fire Diamonds 310", "269",
         "310 💎 Free Fire diamonds, topped up by UID. Best value pack.",
         "Admin tops up 310 diamonds to the buyer's UID."),
        ("🔥 Free Fire Weekly Membership", "169",
         "Free Fire Weekly Membership — daily diamond rewards for 7 days.",
         "Admin activates the Weekly Membership for the buyer's UID."),
        ("🎯 BGMI UC 60", "75",
         "60 UC for BGMI (Battlegrounds Mobile India), topped up by Character ID.",
         "Admin tops up 60 UC to the buyer's Character ID."),
        ("🎯 BGMI UC 325", "380",
         "325 UC for BGMI — the Royal Pass pack. Topped up by Character ID.",
         "Admin tops up 325 UC to the buyer's Character ID."),
        ("🎯 BGMI UC 660", "750",
         "660 UC for BGMI. Topped up by Character ID, usually within minutes.",
         "Admin tops up 660 UC to the buyer's Character ID."),
    ]),
    ("⭐ Telegram Premium", [
        ("⭐ Telegram Premium 3 Months", "957",
         "Telegram Premium for 3 months (official India price ₹957 = 3 x ₹319/mo). Delivered instantly as an official redeem code/gift link in this bot — tap it to activate on YOUR account.",
         "Stock value = official Telegram Premium redeem code or gift link."),
        ("⭐ Telegram Premium 6 Months", "1914",
         "Telegram Premium for 6 months. Delivered instantly as an official redeem code/gift link in this bot.",
         "Stock value = official Telegram Premium redeem code or gift link."),
        ("⭐ Telegram Premium 12 Months", "2399",
         "Telegram Premium for 12 months — lowest monthly price. Delivered instantly as an official redeem code/gift link in this bot.",
         "Stock value = official Telegram Premium redeem code or gift link."),
    ]),
    ("💎 Discord", [
        ("💎 Discord Nitro Basic 1 Month", "289",
         "Discord Nitro Basic (1 month): custom emoji, bigger uploads, HD streaming. Delivered as a gift code/link in this bot.",
         "Stock value = Discord Nitro gift code/link."),
        ("💎 Discord Nitro 1 Month", "889",
         "Discord Nitro (1 month): 2 Server Boosts, Nitro badge, 500MB uploads and more. Delivered as a gift code/link in this bot.",
         "Stock value = Discord Nitro gift code/link."),
        ("💎 Discord Nitro 3 Months", "2667",
         "Discord Nitro for 3 months. Delivered as a gift code/link in this bot right after purchase.",
         "Stock value = Discord Nitro gift code/link."),
        ("💎 Discord Nitro 12 Months", "8900",
         "Discord Nitro for 12 months — best value. Delivered as a gift code/link in this bot.",
         "Stock value = Discord Nitro gift code/link."),
    ]),
    ("🎁 Gift Codes", [
        ("🎮 Steam Wallet Code ₹350", "350",
         "Steam Wallet code worth ₹350. Delivered as a code in this bot right after purchase.",
         "Stock value = Steam wallet code."),
        ("🎁 Google Play Gift Card ₹100", "100",
         "Google Play gift card worth ₹100 (India). Delivered as a code in this bot right after purchase.",
         "Stock value = Google Play code."),
        ("🎁 Google Play Gift Card ₹500", "500",
         "Google Play gift card worth ₹500 (India). Delivered as a code in this bot right after purchase.",
         "Stock value = Google Play code."),
    ]),
]

LAUNCH_PROMO = ("LAUNCH30", "30")  # balance promo: ₹30 free balance, once per user


def _placeholder(product_name: str, index: int) -> str:
    slug = "".join(ch if ch.isalnum() else "-" for ch in product_name).strip("-")[:24]
    return f"LB-{slug}-REPLACE-{index:02d}"


async def seed_catalog() -> dict:
    """Insert the starter catalog (idempotent). Returns counts created."""
    sale_until = datetime.now(timezone.utc) + timedelta(days=SALE_DAYS)
    created = {"categories": 0, "products": 0, "stock": 0, "promo": 0}

    async with Database().session() as s:
        for category_name, products in CATALOG:
            cat_id = (await s.execute(
                select(Categories.id).where(Categories.name == category_name)
            )).scalar()
            if not cat_id:
                cat = Categories(name=category_name)
                s.add(cat)
                await s.flush()
                cat_id = cat.id
                created["categories"] += 1

            for product_name, mrp, description, note in products:
                exists_item = (await s.execute(
                    select(exists().where(Goods.name == product_name))
                )).scalar()
                if not exists_item:
                    s.add(Goods(
                        name=product_name,
                        description=f"{description}\n📩 Delivery: {note}",
                        price=Decimal(mrp),
                        category_id=cat_id,
                        sale_percent=SALE_PERCENT,
                        sale_until=sale_until,
                    ))
                    created["products"] += 1
                    await s.flush()

                item_id = (await s.execute(
                    select(Goods.id).where(Goods.name == product_name)
                )).scalar()
                stock_count = (await s.execute(
                    select(sa_func.count(ItemValues.id)).where(ItemValues.item_id == item_id)
                )).scalar() or 0
                if stock_count == 0 and item_id:
                    for i in range(1, STOCK_PER_PRODUCT + 1):
                        s.add(ItemValues(
                            item_id=item_id,
                            value=_placeholder(product_name, i),
                            is_infinity=False,
                        ))
                    created["stock"] += STOCK_PER_PRODUCT

        # Launch balance promo (redeemable once per user from Profile)
        code, value = LAUNCH_PROMO
        promo_exists = (await s.execute(
            select(exists().where(PromoCodes.code == code))
        )).scalar()
        if not promo_exists:
            s.add(PromoCodes(
                code=code,
                discount_type="balance",
                discount_value=Decimal(value),
                scope="global",
                max_uses=0,
                is_active=True,
            ))
            created["promo"] += 1

    logger.info("seed_catalog: %s", created)
    return created


async def seed_catalog_if_empty() -> dict | None:
    """Seed only when the shop has no categories yet (first boot)."""
    async with Database().session() as s:
        count = (await s.execute(select(sa_func.count(Categories.id)))).scalar() or 0
    if count:
        return None
    return await seed_catalog()


async def update_prices() -> dict:
    """Rewrite MRP + 30% sale for catalog products (existing shops).

    Only products listed in CATALOG are touched; admin-added products and
    their prices are left alone.
    """
    sale_until = datetime.now(timezone.utc) + timedelta(days=SALE_DAYS)
    updated = 0
    async with Database().session() as s:
        for _category, products in CATALOG:
            for product_name, mrp, _desc, _note in products:
                await s.execute(
                    Goods.__table__.update()
                    .where(Goods.name == product_name)
                    .values(price=Decimal(mrp), sale_percent=SALE_PERCENT, sale_until=sale_until)
                )
                updated += 1
    logger.info("update_prices: %d products repriced", updated)
    return {"repriced": updated}


async def _main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Seed the LootBazaar starter catalog")
    parser.add_argument("--update-prices", action="store_true",
                        help="also rewrite MRP/30%% sale for catalog products already in the DB")
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv(encoding="utf-8")
    from bot.logger_mesh import configure_logging
    configure_logging(console=True)
    result = await seed_catalog()
    print(f"Seed complete: {result}")
    if args.update_prices:
        print(f"Prices updated: {await update_prices()}")
    await Database().dispose()


if __name__ == "__main__":
    asyncio.run(_main())
