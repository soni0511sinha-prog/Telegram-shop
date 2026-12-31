"""Admin sale DMs + buyer-facing admin contact list."""
from decimal import Decimal
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot.database.models import Permission
from bot.misc.services import admin_notify
from bot.misc.services.admin_notify import (
    format_admin_contacts, get_admin_contacts, get_admin_ids,
    notify_admins_about_purchase,
)


@pytest.fixture(autouse=True)
def clear_contacts_cache():
    admin_notify._contacts_cache.clear()
    yield
    admin_notify._contacts_cache.clear()


async def _make_admin(user_factory, role_factory, telegram_id=800001):
    role_id = await role_factory(
        name="SHOPADMIN", permissions=Permission.USE | Permission.CATALOG_MANAGE)
    return await user_factory(telegram_id=telegram_id, role_id=role_id)


class TestGetAdminIds:
    async def test_includes_admin_role_and_owner_not_plain_users(
            self, user_factory, role_factory):
        await _make_admin(user_factory, role_factory)
        await user_factory(telegram_id=800002)  # plain USER role

        ids = await get_admin_ids()
        assert 800001 in ids
        assert 999999 in ids  # OWNER_ID from test env, even without a DB row
        assert 800002 not in ids


class TestFormatContacts:
    def test_links_names_and_usernames_excluding_buyer(self):
        contacts = [
            {"id": 111, "name": "Boss <b>Man</b>", "username": "boss"},
            {"id": 222, "name": "222", "username": None},
        ]
        text = format_admin_contacts(contacts, exclude_id=None)
        assert "tg://user?id=111" in text
        assert "@boss" in text
        assert "tg://user?id=222" in text

        without_buyer = format_admin_contacts(contacts, exclude_id=111)
        assert "tg://user?id=111" not in without_buyer


class TestNotifyAdmins:
    async def test_dms_admins_with_buyer_link_and_no_secret(
            self, user_factory, role_factory):
        await _make_admin(user_factory, role_factory)
        await user_factory(telegram_id=800003)

        bot = AsyncMock()
        await notify_admins_about_purchase(
            bot,
            buyer_id=800003,
            buyer_name="Buyer",
            buyer_username="buyerx",
            items=[{
                "name": "🔥 Free Fire Diamonds 100",
                "price": Decimal("62.30"),
                "unique_id": 424242,
                "quantity": 1,
            }],
            total=Decimal("62.30"),
        )

        sent_to = {c.args[0] for c in bot.send_message.await_args_list}
        assert 800001 in sent_to       # DB admin
        assert 999999 in sent_to       # owner
        assert 800003 not in sent_to   # buyer is never DM'd

        text = bot.send_message.await_args_list[0].kwargs.get("text") or \
            bot.send_message.await_args_list[0].args[1]
        assert "Free Fire" in text
        assert "tg://user?id=800003" in text
        assert "@buyerx" in text
        assert "424242" in text
        assert "UID" in text           # manual-delivery hint for top-ups
        assert "LB-" not in text       # delivered secrets are never echoed

    async def test_admin_buying_skips_themselves(self, user_factory, role_factory):
        await _make_admin(user_factory, role_factory)

        bot = AsyncMock()
        await notify_admins_about_purchase(
            bot,
            buyer_id=800001,
            buyer_name="Boss",
            buyer_username=None,
            items=[{"name": "Widget", "price": Decimal("10"), "unique_id": 1}],
        )
        sent_to = {c.args[0] for c in bot.send_message.await_args_list}
        assert 800001 not in sent_to


class TestAdminContactsScreen:
    async def test_handler_lists_admins_with_names(
            self, user_factory, role_factory, make_callback_query, fsm_context, mock_bot):
        from bot.handlers.user.main import admin_contacts_callback_handler

        await _make_admin(user_factory, role_factory)
        await user_factory(telegram_id=800005)
        mock_bot.get_chat = AsyncMock(return_value=SimpleNamespace(
            first_name="BossMan", username="bossman"))

        call = make_callback_query(data="admin_contacts", user_id=800005)
        await admin_contacts_callback_handler(call, fsm_context)

        text = call.message.edit_text.call_args[0][0]
        assert "BossMan" in text
        assert "@bossman" in text
        assert "tg://user?id=800001" in text

    async def test_contacts_fall_back_to_id_without_profile(
            self, user_factory, role_factory):
        await _make_admin(user_factory, role_factory)
        bot = AsyncMock()
        bot.get_chat = AsyncMock(side_effect=Exception("no chat"))

        contacts = await get_admin_contacts(bot)
        mine = [c for c in contacts if c["id"] == 800001]
        assert mine and mine[0]["name"] == "800001" and mine[0]["username"] is None


class TestPurchaseWiring:
    async def test_buy_notifies_admins_and_shows_contacts_on_receipt(
            self, user_factory, role_factory, item_factory,
            make_callback_query, fsm_context):
        from bot.handlers.user.balance_and_payment import buy_item_callback_handler

        await _make_admin(user_factory, role_factory)
        await user_factory(telegram_id=800011, balance=1000)
        await item_factory(name="🔥 Free Fire Diamonds 100", price=89,
                           values=[("SECRET-CODE-1", False)])

        call = make_callback_query(data="buy_item", user_id=800011)
        await fsm_context.update_data(csrf_item="🔥 Free Fire Diamonds 100")

        notify = AsyncMock()
        with patch("bot.handlers.user.balance_and_payment.notify_admins_about_purchase", notify), \
             patch("bot.handlers.user.balance_and_payment.EnvKeys") as env:
            env.PAY_CURRENCY = "INR"
            await buy_item_callback_handler(call, fsm_context)

        # The handler schedules the DM via safe_create_task; let it run.
        for _ in range(10):
            await asyncio.sleep(0)
        notify.assert_called_once()  # bot is positional, details in kwargs
        assert notify.await_count == 1
        kwargs = notify.call_args.kwargs
        assert kwargs["buyer_id"] == 800011
        assert kwargs["items"][0]["name"] == "🔥 Free Fire Diamonds 100"

        receipt_text = str(call.message.edit_text.call_args[0][0])
        assert "tg://user?id=800001" in receipt_text  # admin listed for the buyer
