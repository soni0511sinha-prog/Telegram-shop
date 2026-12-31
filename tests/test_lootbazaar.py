"""LootBazaar additions: starter catalog seed, wallet payments, UI trims."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from bot.database.main import Database
from bot.database.methods.pricing import effective_price
from bot.database.methods.read import check_user, get_item_info
from bot.database.models.main import Goods, ItemValues, Categories, Payments, PromoCodes
from bot.seed import seed_catalog, seed_catalog_if_empty, CATALOG


# ---------------------------------------------------------------- seed ----

class TestSeedCatalog:
    async def test_seed_creates_catalog_at_30_percent_off(self):
        result = await seed_catalog()
        created_names = {p[0] for _c, products in CATALOG for p in products}
        assert result["products"] == len(created_names)
        assert result["categories"] == len(CATALOG)

        for name in created_names:
            info = await get_item_info(name)
            assert info is not None, name
            final, on_sale, original = effective_price(info)
            assert on_sale, name
            assert final == (original * Decimal("0.7")).quantize(Decimal("0.01")), name

    async def test_key_products_exist(self):
        await seed_catalog()
        async with Database().session() as s:
            names = set((await s.execute(select(Goods.name))).scalars().all())
        assert any("Robux" in n for n in names)
        assert any("Free Fire Diamonds" in n for n in names)
        assert any("BGMI UC" in n for n in names)
        assert any("Telegram Premium" in n for n in names)
        assert any("Discord Nitro" in n for n in names)

    async def test_seed_is_idempotent_and_stocks_once(self):
        await seed_catalog()
        again = await seed_catalog()
        assert again["products"] == 0
        assert again["categories"] == 0
        async with Database().session() as s:
            total_stock = len((await s.execute(select(ItemValues))).scalars().all())
        assert total_stock == 10 * sum(len(p) for _c, p in CATALOG)

    async def test_seed_if_empty_skips_nonempty_catalog(self):
        async with Database().session() as s:
            s.add(Categories(name="Existing"))
        assert await seed_catalog_if_empty() is None

    async def test_launch_promo_seeded_once(self):
        await seed_catalog()
        await seed_catalog()
        async with Database().session() as s:
            promos = (await s.execute(select(PromoCodes).where(
                PromoCodes.code == "LAUNCH30"))).scalars().all()
        assert len(promos) == 1
        assert promos[0].discount_type == "balance"


# --------------------------------------------------------------- wallet ----

class TestWalletQuote:
    def test_quote_applies_unique_suffix(self):
        from bot.misc.services.wallet import WalletCoin, quote_crypto_amount
        coin = WalletCoin(coin="USDT", address="TAddress", rate=Decimal("83"), decimals=6)
        with patch("bot.misc.services.wallet.secrets.randbelow", return_value=41):
            amount = quote_crypto_amount(830, coin)
        # 830/83 = 10 exactly, + 42 micro-units suffix
        assert amount == Decimal("10.000042")

    def test_quote_without_suffix_is_exact(self):
        from bot.misc.services.wallet import WalletCoin, quote_crypto_amount
        coin = WalletCoin(coin="USDT", address="TAddress", rate=Decimal("83"), decimals=6)
        assert quote_crypto_amount(415, coin, unique=False) == Decimal("5.000000")

    def test_configured_coins_require_address_and_rate(self, monkeypatch):
        from bot.misc.env import EnvKeys
        # USDT configured, BTC has address but no rate -> excluded.
        monkeypatch.setattr(EnvKeys, "USDT_TRC20_ADDRESS", "TAddr", raising=False)
        monkeypatch.setattr(EnvKeys, "USDT_RATE", "83", raising=False)
        monkeypatch.setattr(EnvKeys, "BTC_ADDRESS", "bc1qaddr", raising=False)
        monkeypatch.setattr(EnvKeys, "BTC_RATE", "", raising=False)
        monkeypatch.setattr(EnvKeys, "ETH_ADDRESS", "", raising=False)
        monkeypatch.setattr(EnvKeys, "TON_ADDRESS", "", raising=False)
        coins = EnvKeys.wallet_coins()
        assert set(coins) == {"USDT"}
        assert coins["USDT"][0] == "TAddr"


class TestWalletParsers:
    def test_trc20_match_and_mismatch(self):
        from bot.misc.services.wallet import parse_trc20_transfers
        payload = {"data": [{
            "token_info": {"symbol": "USDT"},
            "to": "TShop", "from": "TUser", "value": "10000042",
            "transaction_id": "tx1",
        }]}
        assert parse_trc20_transfers(payload, "TShop", Decimal("10.000042")) == "tx1"
        assert parse_trc20_transfers(payload, "TShop", Decimal("10")) is None
        assert parse_trc20_transfers(payload, "TOther", Decimal("10.000042")) is None

    def test_btc_requires_confirmation(self):
        from bot.misc.services.wallet import parse_btc_txs
        base = {"txid": "b1", "vin": [],
                "vout": [{"scriptpubkey_address": "bc1shop", "value": 100000}]}
        unconfirmed = {**base, "status": {"confirmed": False}}
        confirmed = {**base, "status": {"confirmed": True}}
        assert parse_btc_txs([unconfirmed], "bc1shop", Decimal("0.001")) is None
        assert parse_btc_txs([confirmed], "bc1shop", Decimal("0.001")) == "b1"

    def test_ton_match(self):
        from bot.misc.services.wallet import parse_ton_txs
        payload = {"result": [{"hash": "h1", "in_msg": {"source": "UQuser", "value": "1500000000"}}]}
        assert parse_ton_txs(payload, "UQshop", Decimal("1.500000")) == "h1"
        assert parse_ton_txs(payload, "UQshop", Decimal("1.6")) is None

    def test_eth_match(self):
        from bot.misc.services.wallet import parse_eth_txs
        payload = {"status": "1", "result": [{
            "to": "0xShop", "from": "0xUser", "value": str(2 * 10**18),
            "confirmations": "3", "hash": "0xabc",
        }]}
        assert parse_eth_txs(payload, "0xshop", Decimal("2")) == "0xabc"


class TestWalletPaymentFlow:
    async def test_wallet_invoice_then_check_credits_balance_once(
            self, make_callback_query, fsm_context, user_factory):
        from bot.handlers.user.balance_and_payment import checking_payment
        from bot.misc.services.wallet import WalletCoin
        from bot.database.methods.create import create_pending_payment

        await user_factory(telegram_id=700001, balance=0)
        coin = WalletCoin(coin="USDT", address="TShop", rate=Decimal("80"), decimals=6)
        expires = datetime.now(timezone.utc) + timedelta(minutes=10)
        await create_pending_payment(
            "wallet_usdt", "wallet-usdt-token1", 700001, 800, "INR",
            expires_at=expires, crypto_amount=Decimal("10.000042"),
            crypto_currency="USDT", wallet_address="TShop",
        )
        await fsm_context.update_data(
            payment_type="wallet", wallet_external_id="wallet-usdt-token1",
            wallet_coin="USDT", wallet_address="TShop",
            wallet_crypto_amount="10.000042", wallet_expires_at=expires.isoformat(),
            amount=800,
        )

        call = make_callback_query(data="check", user_id=700001)
        found = AsyncMock(return_value="tx_on_chain")
        with patch("bot.handlers.user.balance_and_payment.find_incoming_payment", found), \
             patch("bot.handlers.user.balance_and_payment.EnvKeys") as env:
            env.REFERRAL_PERCENT = 0
            env.PAY_CURRENCY = "INR"
            await checking_payment(call, fsm_context)

        assert (await check_user(700001))["balance"] == Decimal("800")

        # Second check with same invoice: cleared state -> no double credit.
        await fsm_context.update_data(
            payment_type="wallet", wallet_external_id="wallet-usdt-token1",
            wallet_coin="USDT", wallet_address="TShop",
            wallet_crypto_amount="10.000042", wallet_expires_at=expires.isoformat(),
            amount=800,
        )
        with patch("bot.handlers.user.balance_and_payment.find_incoming_payment", found), \
             patch("bot.handlers.user.balance_and_payment.EnvKeys") as env:
            env.REFERRAL_PERCENT = 0
            env.PAY_CURRENCY = "INR"
            await checking_payment(call, fsm_context)
        assert (await check_user(700001))["balance"] == Decimal("800")

    async def test_expired_wallet_invoice_never_credits(
            self, make_callback_query, fsm_context, user_factory):
        from bot.handlers.user.balance_and_payment import checking_payment

        await user_factory(telegram_id=700002, balance=0)
        expires = datetime.now(timezone.utc) - timedelta(minutes=1)
        await fsm_context.update_data(
            payment_type="wallet", wallet_external_id="wallet-usdt-old",
            wallet_coin="USDT", wallet_address="TShop",
            wallet_crypto_amount="10.000042", wallet_expires_at=expires.isoformat(),
            amount=800,
        )
        call = make_callback_query(data="check", user_id=700002)
        await checking_payment(call, fsm_context)
        assert (await check_user(700002))["balance"] == Decimal("0")

    async def test_recovery_expires_dead_wallet_invoices(self, user_factory):
        from bot.misc.services.recovery import RecoveryManager
        from bot.database.methods.create import create_pending_payment
        from unittest.mock import MagicMock

        await user_factory(telegram_id=700003, balance=0)
        expires = datetime.now(timezone.utc) - timedelta(minutes=5)
        created = datetime.now(timezone.utc) - timedelta(minutes=11)
        await create_pending_payment(
            "wallet_usdt", "wallet-usdt-dead", 700003, 500, "INR",
            expires_at=expires, crypto_amount=Decimal("6.25"),
            crypto_currency="USDT", wallet_address="TShop",
        )
        async with Database().session() as s:
            row = (await s.execute(select(Payments).where(
                Payments.external_id == "wallet-usdt-dead"))).scalars().first()
            row.created_at = created

        manager = RecoveryManager(AsyncMock())
        with patch("bot.misc.services.wallet.find_incoming_payment",
                   new=AsyncMock(return_value=None)):
            await manager._recover_wallet_payments()

        async with Database().session() as s:
            row = (await s.execute(select(Payments).where(
                Payments.external_id == "wallet-usdt-dead"))).scalars().first()
            assert row.status == "expired"


# ------------------------------------------------------------ keyboards ----

class TestLootBazaarKeyboards:
    def test_main_menu_has_topup_and_redeem(self):
        from bot.keyboards.inline import main_menu
        cbs = [b.callback_data for row in main_menu(role=1).inline_keyboard for b in row]
        assert "replenish_balance" in cbs
        assert "redeem_promo" in cbs
        assert "shop" in cbs

    def test_payment_choice_lists_wallet_coins(self):
        from bot.keyboards.inline import get_payment_choice
        cbs = [b.callback_data for row in get_payment_choice(["USDT", "TON"]).inline_keyboard for b in row]
        assert "pay_wallet:USDT" in cbs
        assert "pay_wallet:TON" in cbs
        assert "pay_cryptopay" in cbs

    def test_topup_keyboard_has_quick_and_custom(self):
        from bot.keyboards.inline import topup_amount_keyboard
        cbs = [b.callback_data for row in topup_amount_keyboard([100, 500], "INR").inline_keyboard for b in row]
        assert "topup:100" in cbs
        assert "topup_custom" in cbs

    def test_wallet_payment_menu_has_no_url_button(self):
        from bot.keyboards.inline import payment_menu
        markup = payment_menu(None)
        assert all(not b.url for row in markup.inline_keyboard for b in row)
        cbs = [b.callback_data for row in markup.inline_keyboard for b in row]
        assert "check" in cbs


class TestSeedOGPrices:
    """MRP must be the official India price; sale must be 30% below it."""

    OG_PRICES = {
        "🤖 Robux 80": "89",
        "🤖 Robux 400": "399",
        "🤖 Robux 800": "799",
        "🔥 Free Fire Diamonds 100": "89",
        "🔥 Free Fire Diamonds 310": "269",
        "🔥 Free Fire Weekly Membership": "169",
        "🎯 BGMI UC 60": "75",
        "🎯 BGMI UC 325": "380",
        "🎯 BGMI UC 660": "750",
        "⭐ Telegram Premium 3 Months": "957",
        "⭐ Telegram Premium 12 Months": "2399",
        "💎 Discord Nitro Basic 1 Month": "289",
        "💎 Discord Nitro 1 Month": "889",
        "💎 Discord Nitro 12 Months": "8900",
        # Streaming & music (official India prices, month/prepaid as sold)
        "🎵 Spotify Premium 1 Month": "139",
        "🎵 Spotify Premium 12 Months": "1390",
        "▶️ YouTube Premium 1 Month": "159",
        "▶️ YouTube Premium 12 Months": "1490",
        "🎬 Netflix Mobile 1 Month": "149",
        "🎬 Netflix Basic 1 Month": "199",
        "🍎 Apple Music 1 Month": "139",
        "📦 Amazon Prime 1 Month": "299",
        # Game Pass / PS Plus (India)
        "🎮 Xbox Game Pass Ultimate 1 Month": "1089",
        "🕹️ PS Plus Essential 12 Months": "5139",
        # Store codes: face value is the OG price
        "🛒 Google Play (Play Store) Code ₹2,000": "2000",
        "🍎 Apple App Store Code ₹1,000 (India)": "1000",
        "🍎 Apple App Store Code ₹5,000 (India)": "5000",
        "🕹️ PlayStation Store Code ₹2,000 (India)": "2000",
        "📦 Amazon India Gift Card ₹500": "500",
        # Netflix all plans + more OTT (India)
        "🎬 Netflix Standard 1 Month": "499",
        "🎬 Netflix Premium 4K 1 Month": "649",
        "🎬 JioHotstar Mobile 1 Month": "79",
        "🎬 JioHotstar Premium 1 Month": "299",
        "📺 SonyLIV Premium 1 Month": "399",
        "📺 ZEE5 All Access 3 Months": "799",
        # Software & VPN (India)
        "💻 Microsoft 365 Personal 1 Year": "6899",
        "🎨 Canva Pro 1 Year": "4000",
        "🛡️ NordVPN 1 Year": "6249",
        # Jio prepaid: MRP = plan price (face)
        "📱 Jio Prepaid ₹299 · 28 Days": "299",
        "📱 Jio Prepaid ₹349 · 28 Days (5G)": "349",
        "📱 Jio Annual ₹3,599 · 365 Days": "3599",
        "📱 Jio Data Booster ₹69 · 6GB": "69",
    }

    async def test_mrps_are_official_prices_and_sale_is_below(self):
        await seed_catalog()
        for name, og_price in self.OG_PRICES.items():
            info = await get_item_info(name)
            assert info is not None, name
            assert Decimal(str(info["price"])) == Decimal(og_price), name
            final, on_sale, original = effective_price(info)
            assert on_sale and final < original, name
            assert final == (original * Decimal("0.7")).quantize(Decimal("0.01")), name

    async def test_no_sale_price_exceeds_official_price(self):
        await seed_catalog()
        for name, og_price in self.OG_PRICES.items():
            final, _on_sale, _orig = effective_price(await get_item_info(name))
            assert final < Decimal(og_price), name

    async def test_play_and_apple_store_codes_exist_at_all_denominations(self):
        await seed_catalog()
        async with Database().session() as s:
            names = set((await s.execute(select(Goods.name))).scalars().all())
        for expected in (
            "🎁 Google Play Gift Card ₹100", "🎁 Google Play Gift Card ₹500",
            "🛒 Google Play (Play Store) Code ₹200",
            "🛒 Google Play (Play Store) Code ₹1,000",
            "🛒 Google Play (Play Store) Code ₹2,000",
            "🍎 Apple App Store Code ₹500 (India)",
            "🍎 Apple App Store Code ₹1,000 (India)",
            "🍎 Apple App Store Code ₹2,000 (India)",
            "🍎 Apple App Store Code ₹5,000 (India)",
        ):
            assert expected in names, expected

    async def test_update_prices_fixes_tampered_prices(self):
        from bot.seed import update_prices
        await seed_catalog()
        async with Database().session() as s:
            from sqlalchemy import update as sa_update
            await s.execute(sa_update(Goods).where(
                Goods.name == "🔥 Free Fire Diamonds 100").values(price=Decimal("140")))
        await update_prices()
        info = await get_item_info("🔥 Free Fire Diamonds 100")
        assert Decimal(str(info["price"])) == Decimal("89")
