"""DM admins when something is bought, and list admins for buyers.

- ``notify_admins_about_purchase`` — after a successful buy/checkout, every
  admin (role with any admin permission, plus OWNER_ID and HELPER_ID)
  gets a DM: buyer (linked, so they can tap through), items, total and
  order id(s). The delivered secret value is NEVER included.
- ``get_admin_contacts`` / ``format_admin_contacts`` — names + @usernames
  of the admins, shown to the buyer on the receipt and on the
  "Contact admins" screen so the buyer can DM an admin directly (e.g. to
  send their Free Fire UID / BGMI Character ID for a manual top-up).

Admin names/usernames are fetched with ``bot.get_chat`` and cached in
process for 10 minutes — the users table stores only telegram_id/role.
Any failure degrades to showing the numeric id; notification problems
must never break a purchase.
"""
from __future__ import annotations

import logging
import time
from decimal import Decimal

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from sqlalchemy import select

from bot.i18n import esc, localize
from bot.logger_mesh import logger
from bot.misc import EnvKeys

_CONTACTS_TTL_SECONDS = 600
# telegram_id -> (name, username, cached_at)
_contacts_cache: dict[int, tuple[str, str | None, float]] = {}

# Items whose delivery is usually manual (admin tops up by game ID) rather
# than a code the bot already handed over.
_MANUAL_DELIVERY_HINTS = ("diamond", "bgmi", " uc", "robux", "membership", "free fire", "netflix", "amazon prime", "jio", "hotstar", "sonyliv", "zee5")


async def get_admin_ids() -> list[int]:
    """Telegram IDs of everyone who should hear about a sale.

    Admin-role users + the configured OWNER_ID + HELPER_ID (support),
    de-duplicated, order stable (owner first).
    """
    # Local imports: bot.misc is loaded during bot.database's own import
    # chain (dsn -> EnvKeys), so top-level DB imports here would be circular.
    from bot.database import Database
    from bot.database.models import Permission, Role, User

    ids: list[int] = []
    try:
        async with Database().session() as s:
            result = await s.execute(
                select(User.telegram_id)
                .join(Role, User.role_id == Role.id)
                .where(Role.permissions.op("&")(~Permission.USE) != 0)
                .order_by(User.telegram_id)
            )
            ids = [int(row[0]) for row in result.all()]
    except Exception as e:
        logger.warning("get_admin_ids failed: %s", e)

    for extra in (EnvKeys.OWNER_ID, EnvKeys.HELPER_ID):
        try:
            extra_id = int(extra) if extra else 0
        except (TypeError, ValueError):
            continue
        if extra_id and extra_id not in ids:
            ids.insert(0, extra_id)
    return ids


def _clean_str(value) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


async def get_admin_contacts(bot) -> list[dict]:
    """[{id, name, username}] for every admin; name falls back to the id."""
    admin_ids = await get_admin_ids()
    now = time.time()
    contacts: list[dict] = []
    for admin_id in admin_ids:
        cached = _contacts_cache.get(admin_id)
        if cached and now - cached[2] < _CONTACTS_TTL_SECONDS:
            name, username = cached[0], cached[1]
        else:
            name, username = str(admin_id), None
            if bot is not None:
                try:
                    chat = await bot.get_chat(admin_id)
                    name = _clean_str(getattr(chat, "first_name", None)) or name
                    username = _clean_str(getattr(chat, "username", None))
                except Exception:
                    pass  # admin may have blocked the bot / chat unavailable
            _contacts_cache[admin_id] = (name, username, now)
        contacts.append({"id": admin_id, "name": name, "username": username})
    return contacts


def format_admin_contacts(contacts: list[dict], exclude_id: int | None = None) -> str:
    """HTML list of admins a buyer can DM (tg:// deep links + @usernames)."""
    lines = []
    for contact in contacts:
        if exclude_id is not None and contact["id"] == exclude_id:
            continue
        label = esc(contact["name"])
        line = f"• <a href='tg://user?id={contact['id']}'>{label}</a>"
        if contact.get("username"):
            line += f" (@{esc(contact['username'])})"
        lines.append(line)
    return "\n".join(lines)


def _needs_manual_delivery(item_name: str) -> bool:
    lowered = f" {item_name.lower()} "
    return any(hint in lowered for hint in _MANUAL_DELIVERY_HINTS)


async def notify_admins_about_purchase(
        bot,
        *,
        buyer_id: int,
        buyer_name: str,
        buyer_username: str | None,
        items: list[dict],
        total=None,
) -> None:
    """DM every admin (except the buyer) about a completed purchase.

    ``items``: [{"name": str, "price": Decimal, "unique_id": int|None,
    "quantity": int (optional)}]. Never raises.
    """
    try:
        if bot is None or not items:
            return
        admin_ids = await get_admin_ids()

        username_part = f" @{esc(buyer_username)}" if buyer_username else ""
        lines = [
            localize("admin_notify.title"),
            localize(
                "admin_notify.buyer",
                id=buyer_id, name=esc(buyer_name or buyer_id), username=username_part,
            ),
        ]
        for item in items:
            qty = int(item.get("quantity") or 1)
            lines.append(localize(
                "admin_notify.item",
                name=esc(item["name"]),
                qty=qty,
                price=item.get("price"),
                currency=EnvKeys.PAY_CURRENCY,
                order=item.get("unique_id") or "—",
            ))
        if total is not None:
            lines.append(localize(
                "admin_notify.total",
                total=Decimal(str(total)).quantize(Decimal("0.01")),
                currency=EnvKeys.PAY_CURRENCY,
            ))
        if any(_needs_manual_delivery(str(item.get("name") or "")) for item in items):
            lines.append(localize("admin_notify.manual_delivery"))

        text = "\n".join(lines)
        for admin_id in admin_ids:
            if admin_id == buyer_id:
                continue
            try:
                await bot.send_message(admin_id, text, parse_mode="HTML")
            except (TelegramBadRequest, TelegramForbiddenError) as e:
                logger.debug("Admin notify DM to %s failed: %s", admin_id, e)
            except Exception as e:
                logger.warning("Admin notify DM to %s failed: %s", admin_id, e)
    except Exception as e:  # a broken notification must never break a sale
        logger.warning("notify_admins_about_purchase failed: %s", e)


async def admin_contacts_block(bot, exclude_id: int | None = None) -> str:
    """Header + tappable admin list for receipts; '' when nobody to list."""
    try:
        contacts = await get_admin_contacts(bot)
    except Exception as e:
        logger.warning("admin_contacts_block failed: %s", e)
        return ""
    listing = format_admin_contacts(contacts, exclude_id=exclude_id)
    if not listing:
        return ""
    return f"\n\n{localize('purchase.admins_header')}\n{listing}"
