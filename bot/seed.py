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
- Steam/Google Play/Apple/PlayStation/Amazon codes: face value (India region)
- Streaming (India): Spotify ₹139/mo (₹1,390/yr), YouTube Premium prepaid
  ₹159/₹459/₹1,490, Netflix Mobile ₹149/Basic ₹199, Apple Music ₹139,
  Amazon Prime ₹299/mo
- Netflix (India): Mobile ₹149 / Basic ₹199 / Standard ₹499 / Premium ₹649;
  JioHotstar ₹79/₹299, SonyLIV Premium ₹399/mo, ZEE5 ₹799/3mo
- Microsoft 365 Personal (India) ₹689/mo, ₹6,899/yr; Canva Pro ₹500/mo,
  ₹4,000/yr; NordVPN 1-yr Basic ≈₹6,249 (US$64.68 before GST)
- Jio prepaid (India): ₹299/28d, ₹349/28d 5G, ₹799/84d, ₹899/90d,
  ₹3,599/365d, data booster ₹69/6GB — MRP = plan price (face)
- Xbox Game Pass Ultimate (India) ₹1,089/mo; PS Plus Essential (India)
  ₹649/₹1,559/₹5,139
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
    ("🎬 Streaming & Music", [
        ("🎵 Spotify Premium 1 Month", "139",
         "Spotify Premium Standard for 1 month (India price ₹139/mo): ad-free music, offline downloads. Delivered as a code in this bot — redeem at spotify.com/redeem.",
         "Stock value = Spotify Premium code (India/global as stocked)."),
        ("🎵 Spotify Premium 12 Months", "1390",
         "Spotify Premium Standard for 12 months prepaid (official ₹1,390/yr). Delivered as a code in this bot.",
         "Stock value = Spotify Premium 12-month code."),
        ("▶️ YouTube Premium 1 Month", "159",
         "YouTube Premium prepaid pass for 1 month (official prepaid ₹159): ad-free videos, background play, downloads + YouTube Music Premium. Delivered as a code/link in this bot.",
         "Stock value = YouTube Premium prepaid code/link."),
        ("▶️ YouTube Premium 12 Months", "1490",
         "YouTube Premium prepaid pass for 12 months (official prepaid ₹1,490/yr). Delivered as a code/link in this bot.",
         "Stock value = YouTube Premium prepaid code/link."),
        ("🎬 Netflix Mobile 1 Month", "149",
         "Netflix Mobile plan for 1 month (India ₹149/mo): watch on phone/tablet. Delivered via profile/code as instructed by an admin — DM an admin after buying.",
         "Admin delivers a Netflix Mobile profile/code."),
        ("🎬 Netflix Basic 1 Month", "199",
         "Netflix Basic plan for 1 month (India ₹199/mo). Delivered via profile/code as instructed by an admin — DM an admin after buying.",
         "Admin delivers a Netflix Basic profile/code."),
        ("🍎 Apple Music 1 Month", "139",
         "Apple Music Individual for 1 month (India ₹139/mo): 100M+ songs, lossless. Delivered as a code/link in this bot (India Apple ID).",
         "Stock value = Apple Music code/link (India)."),
        ("📦 Amazon Prime 1 Month", "299",
         "Amazon Prime for 1 month (India ₹299/mo): fast delivery, Prime Video, deals. Admin activates/delivers after purchase — DM an admin.",
         "Admin activates Amazon Prime for the buyer."),
        ("🎬 Netflix Standard 1 Month", "499",
         "Netflix Standard plan for 1 month (India ₹499/mo): Full HD on 2 screens. Delivered via profile/code as instructed by an admin — DM an admin after buying.",
         "Admin delivers a Netflix Standard profile/code."),
        ("🎬 Netflix Premium 4K 1 Month", "649",
         "Netflix Premium plan for 1 month (India ₹649/mo): 4K Ultra HD + HDR on 4 screens. Delivered via profile/code as instructed by an admin — DM an admin after buying.",
         "Admin delivers a Netflix Premium 4K profile/code."),
        ("🎬 JioHotstar Mobile 1 Month", "79",
         "JioHotstar Mobile plan for 1 month (India ₹79/mo): watch on phone. Delivered as account/subscription via an admin — DM an admin after buying.",
         "Admin delivers a JioHotstar Mobile subscription."),
        ("🎬 JioHotstar Premium 1 Month", "299",
         "JioHotstar Premium for 1 month (India ₹299/mo): all devices, 4K, no ads. Delivered via an admin — DM an admin after buying.",
         "Admin delivers a JioHotstar Premium subscription."),
        ("📺 SonyLIV Premium 1 Month", "399",
         "SonyLIV Premium for 1 month (India ₹399/mo): SonyLIV originals, TV shows and live sports on all devices. Delivered via an admin — DM an admin after buying.",
         "Admin delivers a SonyLIV Premium subscription."),
        ("📺 ZEE5 All Access 3 Months", "799",
         "ZEE5 All Access for 3 months (India ₹799/3 months): premium shows, movies and TV on all devices. Delivered via an admin — DM an admin after buying.",
         "Admin delivers a ZEE5 All Access subscription."),
    ]),
    ("🎮 Game Pass & PS Plus", [
        ("🎮 Xbox Game Pass Ultimate 1 Month", "1089",
         "Xbox Game Pass Ultimate for 1 month (India ₹1,089/mo): 100s of games on PC/console/cloud + EA Play. Delivered as a code in this bot — redeem at microsoft.com/redeem.",
         "Stock value = Xbox Game Pass Ultimate code."),
        ("🎮 Xbox Game Pass Ultimate 3 Months", "3267",
         "Xbox Game Pass Ultimate for 3 months (3 × ₹1,089). Delivered as a code in this bot.",
         "Stock value = Xbox Game Pass Ultimate code."),
        ("🕹️ PS Plus Essential 1 Month", "649",
         "PlayStation Plus Essential for 1 month (India ₹649): online multiplayer + monthly games. India PSN account only. Delivered as a code in this bot.",
         "Stock value = PS Plus Essential 1-month code (India)."),
        ("🕹️ PS Plus Essential 3 Months", "1559",
         "PlayStation Plus Essential for 3 months (India ₹1,559). India PSN account only. Delivered as a code in this bot.",
         "Stock value = PS Plus Essential 3-month code (India)."),
        ("🕹️ PS Plus Essential 12 Months", "5139",
         "PlayStation Plus Essential for 12 months (India ₹5,139/yr — cheapest per month). India PSN account only. Delivered as a code in this bot.",
         "Stock value = PS Plus Essential 12-month code (India)."),
    ]),
    ("💻 Software & VPN", [
        ("💻 Microsoft 365 Personal 1 Month", "689",
         "Microsoft 365 Personal for 1 month (India ₹689/mo): Word, Excel, PowerPoint, Outlook + Copilot, 1 TB OneDrive. Delivered as a code/link in this bot (India account).",
         "Stock value = Microsoft 365 Personal code/link."),
        ("💻 Microsoft 365 Personal 1 Year", "6899",
         "Microsoft 365 Personal for 1 year (India ₹6,899/yr): premium Office apps + Copilot, 1 TB OneDrive. Delivered as a code/link in this bot (India account).",
         "Stock value = Microsoft 365 Personal code/link."),
        ("🎨 Canva Pro 1 Month", "500",
         "Canva Pro for 1 month (India ₹500/mo): premium templates, BG remover, brand kit. Delivered as an invite/activation in this bot — DM an admin if you need help activating.",
         "Stock value = Canva Pro invite/activation link."),
        ("🎨 Canva Pro 1 Year", "4000",
         "Canva Pro for 1 year (India ₹4,000/yr). Delivered as an invite/activation in this bot.",
         "Stock value = Canva Pro invite/activation link."),
        ("🛡️ NordVPN 1 Year", "6249",
         "NordVPN Basic for 1 year (official India-page price ≈₹6,249 = US$64.68 before GST): fast VPN on 10 devices. Delivered as a code/link in this bot.",
         "Stock value = NordVPN activation code/link."),
    ]),
    ("📱 Jio Recharge", [
        ("📱 Jio Prepaid ₹299 · 28 Days", "299",
         "Jio prepaid recharge ₹299 for your Jio number: 1.5GB/day, unlimited calling, 28 days validity. After buying, DM an admin your Jio number — recharged within minutes (or admin stocks a Jio coupon PIN as the value).",
         "Admin recharges the buyer's Jio number (buyer DMs the number after purchase)."),
        ("📱 Jio Prepaid ₹349 · 28 Days (5G)", "349",
         "Jio prepaid recharge ₹349: 2GB/day, unlimited calling, 28 days + Unlimited 5G on eligible plans/devices. After buying, DM an admin your Jio number.",
         "Admin recharges the buyer's Jio number (buyer DMs the number after purchase)."),
        ("📱 Jio Prepaid ₹799 · 84 Days", "799",
         "Jio prepaid recharge ₹799: 1.5GB/day, unlimited calling, 84 days validity. After buying, DM an admin your Jio number.",
         "Admin recharges the buyer's Jio number (buyer DMs the number after purchase)."),
        ("📱 Jio Prepaid ₹899 · 90 Days", "899",
         "Jio prepaid recharge ₹899: 2GB/day + 20GB extra, unlimited calling, 90 days, Unlimited 5G eligible. After buying, DM an admin your Jio number.",
         "Admin recharges the buyer's Jio number (buyer DMs the number after purchase)."),
        ("📱 Jio Annual ₹3,599 · 365 Days", "3599",
         "Jio annual recharge ₹3,599: 2.5GB/day, unlimited calling, 365 days validity + Unlimited 5G eligible. One recharge for the whole year. After buying, DM an admin your Jio number.",
         "Admin recharges the buyer's Jio number (buyer DMs the number after purchase)."),
        ("📱 Jio Data Booster ₹69 · 6GB", "69",
         "Jio data booster ₹69: extra 6GB data voucher for a Jio number with an active base plan. After buying, DM an admin your Jio number.",
         "Admin applies the 6GB data booster to the buyer's Jio number."),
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
        ("🛒 Google Play (Play Store) Code ₹200", "200",
         "Google Play code worth ₹200 for the India Play Store: apps, games, UC/diamonds, subscriptions. Delivered instantly as a code in this bot — redeem in Play Store → Redeem. India accounts only.",
         "Stock value = Google Play India code ₹200."),
        ("🛒 Google Play (Play Store) Code ₹1,000", "1000",
         "Google Play code worth ₹1,000 for the India Play Store. Delivered instantly as a code in this bot — redeem in Play Store → Redeem. India accounts only.",
         "Stock value = Google Play India code ₹1,000."),
        ("🛒 Google Play (Play Store) Code ₹2,000", "2000",
         "Google Play code worth ₹2,000 for the India Play Store. Delivered instantly as a code in this bot — redeem in Play Store → Redeem. India accounts only.",
         "Stock value = Google Play India code ₹2,000."),
        ("🍎 Apple App Store Code ₹500 (India)", "500",
         "Apple App Store & iTunes code worth ₹500 (India): apps, games, in-app purchases, Apple Music/iCloud. Delivered instantly as a 16-digit code in this bot — redeem in App Store → profile photo → Redeem. India Apple ID only, never expires.",
         "Stock value = Apple App Store & iTunes India code ₹500."),
        ("🍎 Apple App Store Code ₹1,000 (India)", "1000",
         "Apple App Store & iTunes code worth ₹1,000 (India). Delivered instantly as a 16-digit code in this bot — redeem in App Store → profile photo → Redeem. India Apple ID only, never expires.",
         "Stock value = Apple App Store & iTunes India code ₹1,000."),
        ("🍎 Apple App Store Code ₹2,000 (India)", "2000",
         "Apple App Store & iTunes code worth ₹2,000 (India). Delivered instantly as a 16-digit code in this bot — redeem in App Store → profile photo → Redeem. India Apple ID only, never expires.",
         "Stock value = Apple App Store & iTunes India code ₹2,000."),
        ("🍎 Apple App Store Code ₹5,000 (India)", "5000",
         "Apple App Store & iTunes code worth ₹5,000 (India). Delivered instantly as a 16-digit code in this bot — redeem in App Store → profile photo → Redeem. India Apple ID only, never expires.",
         "Stock value = Apple App Store & iTunes India code ₹5,000."),
        ("🕹️ PlayStation Store Code ₹1,000 (India)", "1000",
         "PlayStation Store wallet code worth ₹1,000 (India): games, add-ons, PS Plus. Delivered instantly as a code in this bot — redeem via PS Store. India PSN account only.",
         "Stock value = PlayStation Store India code ₹1,000."),
        ("🕹️ PlayStation Store Code ₹2,000 (India)", "2000",
         "PlayStation Store wallet code worth ₹2,000 (India). Delivered instantly as a code in this bot — redeem via PS Store. India PSN account only.",
         "Stock value = PlayStation Store India code ₹2,000."),
        ("🕹️ PlayStation Store Code ₹5,000 (India)", "5000",
         "PlayStation Store wallet code worth ₹5,000 (India). Delivered instantly as a code in this bot — redeem via PS Store. India PSN account only.",
         "Stock value = PlayStation Store India code ₹5,000."),
        ("📦 Amazon India Gift Card ₹500", "500",
         "Amazon.in gift card worth ₹500: balance for shopping, Prime, Kindle, Audible. Delivered instantly as a claim code in this bot — redeem on amazon.in gift-card page. India accounts only.",
         "Stock value = Amazon.in gift card claim code ₹500."),
        ("📦 Amazon India Gift Card ₹1,000", "1000",
         "Amazon.in gift card worth ₹1,000. Delivered instantly as a claim code in this bot — redeem on amazon.in gift-card page. India accounts only.",
         "Stock value = Amazon.in gift card claim code ₹1,000."),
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
