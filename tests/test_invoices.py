"""Invoices: PDF rendering, storage, the My Invoices screen, purchase wiring."""
import asyncio
import datetime
import re
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

from bot.database.methods.invoice import (
    create_invoice, get_invoice_for_user, get_user_invoices,
)
from bot.misc.services.invoice import (
    build_invoice_pdf, clean_pdf_text, format_money, invoice_number,
    record_and_send_invoice, send_invoice_document,
)


def _sample_invoice(**overrides):
    inv = {
        "id": 123,
        "user_id": 800011,
        "currency": "INR",
        "payment_method": "balance",
        "status": "paid",
        "total": "699.60",
        "created_at": datetime.datetime(2026, 12, 31, 10, 30,
                                       tzinfo=datetime.timezone.utc),
        "items": [{
            "name": "🎬 Netflix Standard 1 Month",
            "price": "349.30",
            "quantity": 2,
            "values": ["CODE-AAAA-1111", "CODE-BBBB-2222"],
            "unique_ids": [111, 222],
        }],
    }
    inv.update(overrides)
    return inv


class TestPdfRendering:
    def test_pdf_bytes_are_a_real_pdf(self):
        pdf = build_invoice_pdf(_sample_invoice(), "Test Buyer", "testbuyer")
        assert pdf.startswith(b"%PDF-")
        assert len(pdf) > 800

    def test_pdf_survives_edge_case_data(self):
        inv = _sample_invoice(
            items=[], total="0", created_at=None,
        )
        pdf = build_invoice_pdf(inv, "", None)
        assert pdf.startswith(b"%PDF-")

    def test_invoice_number_format(self):
        # Test .env uses the default brand LootBazaar -> LB prefix.
        assert re.fullmatch(r"LB-\d{6}", invoice_number(42))
        assert invoice_number(42).endswith("000042")

    def test_format_money(self):
        assert format_money("349.3", "INR") == "Rs. 349.30"
        assert format_money(Decimal("1000000"), "INR") == "Rs. 1,000,000.00"
        assert format_money("12", "USD") == "USD 12.00"
        assert format_money("not-a-number", "INR") == "Rs. 0.00"

    def test_clean_pdf_text(self):
        assert clean_pdf_text("🎬 Netflix ₹499 — new") == "Netflix Rs. 499 - new"
        assert clean_pdf_text("  spaced   out  ") == "spaced out"
        assert clean_pdf_text(None) == ""


class TestInvoiceStorage:
    async def test_create_and_fetch_roundtrip(self, user_factory):
        await user_factory(telegram_id=810001)
        inv = await create_invoice(
            user_id=810001,
            items=[{"name": "Widget", "price": 10, "quantity": 2,
                    "values": ["V1", "V2"], "unique_ids": [7, 8]}],
            total=Decimal("20"),
            currency="INR",
        )
        assert inv["id"] > 0
        assert Decimal(inv["total"]) == Decimal("20")
        assert inv["items"][0]["price"] == "10"
        assert inv["items"][0]["quantity"] == 2
        assert inv["items"][0]["values"] == ["V1", "V2"]

        fetched = await get_invoice_for_user(inv["id"], 810001)
        assert fetched["id"] == inv["id"]
        # Another buyer cannot fetch it.
        assert await get_invoice_for_user(inv["id"], 810002) is None

    async def test_user_invoices_newest_first(self, user_factory):
        await user_factory(telegram_id=810003)
        first = await create_invoice(810003, [], 10)
        second = await create_invoice(810003, [], 20)
        mine = await get_user_invoices(810003)
        assert [i["id"] for i in mine] == [second["id"], first["id"]]
        assert await get_user_invoices(810099) == []


class TestSendDocument:
    async def test_record_and_send_returns_id_and_sends_pdf(self, user_factory, mock_bot):
        await user_factory(telegram_id=810011)
        mock_bot.send_document = AsyncMock()
        invoice_id = await record_and_send_invoice(
            mock_bot, user_id=810011, buyer_name="Buyer", buyer_username="buyer1",
            items=[{"name": "Widget", "price": "10", "quantity": 1,
                    "values": ["V1"], "unique_ids": [5]}],
            total="10", currency="INR",
        )
        assert invoice_id
        mock_bot.send_document.assert_awaited_once()
        kwargs = mock_bot.send_document.call_args.kwargs
        assert kwargs["chat_id"] == 810011
        assert kwargs["document"].filename.startswith("invoice-LB-")
        assert kwargs["document"].filename.endswith(".pdf")

        stored = await get_user_invoices(810011)
        assert len(stored) == 1 and stored[0]["id"] == invoice_id

    async def test_send_failure_never_raises(self, user_factory, mock_bot):
        await user_factory(telegram_id=810012)
        mock_bot.send_document = AsyncMock(side_effect=Exception("blocked"))
        invoice_id = await record_and_send_invoice(
            mock_bot, user_id=810012,
            items=[{"name": "W", "price": "1", "quantity": 1}],
            total="1", currency="INR",
        )
        assert invoice_id  # stored even though the DM failed

    async def test_storage_failure_returns_none(self, user_factory, mock_bot):
        await user_factory(telegram_id=810013)
        mock_bot.send_document = AsyncMock()
        with patch("bot.database.methods.invoice.create_invoice",
                   side_effect=RuntimeError("db down")):
            # record_and_send_invoice imports create_invoice lazily at call
            # time from the methods module, so patch the service's view too.
            with patch("bot.misc.services.invoice.logger") as _log:
                result = await record_and_send_invoice(
                    mock_bot, user_id=810013,
                    items=[{"name": "W", "price": "1", "quantity": 1}],
                    total="1", currency="INR",
                )
        assert result is None
        mock_bot.send_document.assert_not_awaited()


class TestMyInvoicesScreen:
    async def test_empty_state(self, user_factory, make_callback_query, fsm_context):
        from bot.handlers.user.main import my_invoices_callback_handler

        await user_factory(telegram_id=810021)
        call = make_callback_query(data="my_invoices", user_id=810021)
        await my_invoices_callback_handler(call, fsm_context)

        text = call.message.edit_text.call_args[0][0]
        assert text == "invoices.empty"  # mocked localize returns the key

    async def test_lists_invoices_with_download_buttons(
            self, user_factory, make_callback_query, fsm_context):
        from bot.handlers.user.main import my_invoices_callback_handler

        await user_factory(telegram_id=810022)
        inv = await create_invoice(810022, [{"name": "W", "price": "10",
                                              "quantity": 1}], 10)

        call = make_callback_query(data="my_invoices", user_id=810022)
        await my_invoices_callback_handler(call, fsm_context)

        text = call.message.edit_text.call_args[0][0]
        assert text == "invoices.title"
        markup = call.message.edit_text.call_args[1]["reply_markup"]
        cbs = [b.callback_data for row in markup.inline_keyboard for b in row]
        assert f"invoice:{inv['id']}" in cbs
        labels = [b.text for row in markup.inline_keyboard for b in row]
        assert any("LB-" in label for label in labels)

    async def test_download_own_invoice_sends_pdf(
            self, user_factory, make_callback_query, fsm_context, mock_bot):
        from bot.handlers.user.main import invoice_download_handler

        await user_factory(telegram_id=810023)
        inv = await create_invoice(810023, [{"name": "W", "price": "10",
                                              "quantity": 1, "values": ["V1"]}], 10)
        mock_bot.send_document = AsyncMock()

        call = make_callback_query(data=f"invoice:{inv['id']}", user_id=810023)
        await invoice_download_handler(call, fsm_context)

        mock_bot.send_document.assert_awaited_once()
        assert call.answer.call_args[0][0] == "invoices.sent"
        assert call.answer.call_args[1].get("show_alert") is False

    async def test_download_other_users_invoice_is_refused(
            self, user_factory, make_callback_query, fsm_context, mock_bot):
        from bot.handlers.user.main import invoice_download_handler

        await user_factory(telegram_id=810024)
        await user_factory(telegram_id=810025)
        inv = await create_invoice(810024, [], 10)
        mock_bot.send_document = AsyncMock()

        call = make_callback_query(data=f"invoice:{inv['id']}", user_id=810025)
        await invoice_download_handler(call, fsm_context)

        mock_bot.send_document.assert_not_awaited()
        assert call.answer.call_args[0][0] == "invoices.not_found"
        assert call.answer.call_args[1].get("show_alert") is True

    async def test_download_malformed_callback_is_refused(
            self, user_factory, make_callback_query, fsm_context, mock_bot):
        from bot.handlers.user.main import invoice_download_handler

        await user_factory(telegram_id=810026)
        mock_bot.send_document = AsyncMock()
        call = make_callback_query(data="invoice:garbage", user_id=810026)
        await invoice_download_handler(call, fsm_context)
        mock_bot.send_document.assert_not_awaited()
        assert call.answer.call_args[1].get("show_alert") is True


class TestPurchaseWiring:
    async def test_single_buy_creates_invoice_and_sends_pdf(
            self, user_factory, item_factory, make_callback_query, fsm_context, mock_bot):
        from bot.handlers.user.balance_and_payment import buy_item_callback_handler

        await user_factory(telegram_id=810031, balance=1000)
        await item_factory(name="🔥 Free Fire Diamonds 100", price=89,
                           values=[("SECRET-CODE-1", False)])

        call = make_callback_query(data="buy_item", user_id=810031)
        await fsm_context.update_data(csrf_item="🔥 Free Fire Diamonds 100")

        notify = AsyncMock()
        mock_bot.send_document = AsyncMock()
        with patch("bot.handlers.user.balance_and_payment.notify_admins_about_purchase", notify), \
             patch("bot.handlers.user.balance_and_payment.EnvKeys") as env:
            env.PAY_CURRENCY = "INR"
            await buy_item_callback_handler(call, fsm_context)

        for _ in range(10):
            await asyncio.sleep(0)

        invoices = await get_user_invoices(810031)
        assert len(invoices) == 1
        assert invoices[0]["items"][0]["name"] == "🔥 Free Fire Diamonds 100"
        assert invoices[0]["items"][0]["values"] == ["SECRET-CODE-1"]
        assert Decimal(invoices[0]["total"]) == Decimal("89")
        mock_bot.send_document.assert_awaited_once()

    async def test_cart_checkout_creates_aggregated_invoice(
            self, user_factory, item_factory, make_callback_query, fsm_context, mock_bot):
        from bot.database.methods.create import add_to_cart
        from bot.handlers.user.cart import cart_checkout_confirm_handler

        await user_factory(telegram_id=810041, balance=1000)
        await item_factory(name="TwinItem", price=10, values=[("a", False), ("b", False)])
        await add_to_cart(810041, "TwinItem", quantity=2)

        notify = AsyncMock()
        mock_bot.send_document = AsyncMock()
        call = make_callback_query(data="cart_checkout_confirm", user_id=810041)
        with patch("bot.handlers.user.cart.notify_admins_about_purchase", notify):
            await cart_checkout_confirm_handler(call, fsm_context)

        for _ in range(10):
            await asyncio.sleep(0)

        invoices = await get_user_invoices(810041)
        assert len(invoices) == 1
        line = invoices[0]["items"][0]
        assert line["name"] == "TwinItem"
        assert line["quantity"] == 2
        assert sorted(line["values"]) == ["a", "b"]
        assert Decimal(invoices[0]["total"]) == Decimal("20")
        mock_bot.send_document.assert_awaited_once()
