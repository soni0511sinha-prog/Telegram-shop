from datetime import datetime
from typing import Optional

from aiogram import Router, F
from aiogram.types import CallbackQuery, Message
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from bot.i18n import localize
from bot.database.models import Permission
from bot.database.methods import get_all_users
from bot.keyboards import back, close, simple_buttons
from bot.database.methods.audit import log_audit
from bot.filters import HasPermissionFilter
from bot.handlers.other import caller_name
from bot.misc import BroadcastMessage, sanitize_html
from bot.misc.services import BroadcastManager, BroadcastStats
from bot.states import BroadcastFSM

router = Router()

# Per-admin broadcast managers. Keyed by admin id so two admins don't clobber
# each other's manager, and so a re-entrant second message (the FSM stays in
# waiting_message for the whole send) can be rejected while one is in flight.
# A reserved slot holds None until the manager is constructed.
broadcast_managers: dict[int, Optional[BroadcastManager]] = {}


def _cancel_keyboard():
    """Progress-message keyboard with a working cancel button."""
    return simple_buttons([(localize("broadcast.btn.cancel"), "cancel_broadcast")])


def _preview_keyboard():
    """Confirm/cancel buttons under the broadcast preview."""
    return simple_buttons(
        [
            (localize("broadcast.btn.confirm_send"), "broadcast_confirm"),
            (localize("broadcast.btn.cancel_draft"), "broadcast_cancel_draft"),
        ]
    )


@router.callback_query(F.data == "send_message", HasPermissionFilter(permission=Permission.BROADCAST))
async def send_message_callback_handler(call: CallbackQuery, state: FSMContext):
    """Beginning of mailing: ask for the message text."""
    await call.message.edit_text(
        localize("broadcast.prompt"),
        reply_markup=back("console"),
    )
    await state.set_state(BroadcastFSM.waiting_message)


@router.message(BroadcastFSM.waiting_message, F.text)
async def broadcast_messages(message: Message, state: FSMContext):
    """Receive the draft, sanitize it and show a preview with Confirm/Cancel.

    Nothing is sent to users at this stage — the admin confirms first, so a
    typo cannot blast the whole user base.
    """
    admin_id = message.from_user.id

    if admin_id in broadcast_managers:
        await message.answer(localize("broadcast.already_running"))
        return

    try:
        broadcast_msg = BroadcastMessage(
            text=message.text,
            parse_mode="HTML"
        )
        safe_text = sanitize_html(broadcast_msg.text) if broadcast_msg.parse_mode == "HTML" else broadcast_msg.text

        users = await get_all_users()
        user_ids = [int(row[0]) for row in users]

        await message.delete()
        await state.update_data(broadcast_text=safe_text, broadcast_total=len(user_ids))
        await message.answer(
            localize("broadcast.preview", count=len(user_ids), preview=safe_text),
            reply_markup=_preview_keyboard(),
        )
        await state.set_state(BroadcastFSM.waiting_confirm)

    except Exception as e:
        await message.answer(
            localize("errors.invalid_data"),
            reply_markup=back("send_message")
        )
        await log_audit("broadcast_error", level="ERROR", user_id=admin_id, details=str(e))
        await state.clear()


async def _execute_broadcast(admin_id: int, safe_text: str, progress_msg, admin_name: str, bot=None):
    """Send ``safe_text`` to every user, editing ``progress_msg`` as it goes."""
    users = await get_all_users()
    user_ids = [int(row[0]) for row in users]

    try:
        await progress_msg.edit_text(
            localize("broadcast.creating", ids=len(user_ids)),
            reply_markup=_cancel_keyboard()
        )
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        # A stale/uneditable preview message must not abort the send itself.
        await log_audit("broadcast_progress_fail", level="WARNING", details=str(e))

    async def update_progress(stats: BroadcastStats):
        progress = (stats.sent + stats.failed + stats.blocked) / stats.total * 100 if stats.total else 0

        try:
            await progress_msg.edit_text(
                localize("broadcast.progress",
                         progress=progress,
                         sent=stats.sent,
                         total=stats.total,
                         failed=stats.failed,
                         time=int((datetime.now() - stats.start_time).total_seconds())),
                reply_markup=_cancel_keyboard()
            )
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            await log_audit("broadcast_progress_fail", level="WARNING", details=str(e))

    manager = BroadcastManager(bot=bot or getattr(progress_msg, "bot", None))
    broadcast_managers[admin_id] = manager

    stats = await manager.broadcast(
        user_ids=user_ids,
        text=safe_text,
        reply_markup=close(),
        parse_mode="HTML",
        progress_callback=update_progress
    )

    duration = int(stats.duration) if stats.duration else 0
    try:
        await progress_msg.edit_text(
            localize("broadcast.done",
                     total=stats.total,
                     sent=stats.sent,
                     failed=stats.failed,
                     blocked=stats.blocked,
                     success=f"{stats.success_rate:.1f}",
                     duration=duration),
            reply_markup=back("send_message")
        )
    except TelegramBadRequest as e:
        await log_audit("broadcast_final_edit_fail", level="WARNING", details=str(e))

    await log_audit("broadcast_sent", user_id=admin_id,
                    details=f"admin={admin_name}, delivered={stats.sent}/{stats.total}, duration={duration}s")


@router.callback_query(F.data == "broadcast_confirm", HasPermissionFilter(permission=Permission.BROADCAST))
async def confirm_broadcast_handler(call: CallbackQuery, state: FSMContext):
    """Admin tapped Confirm on the preview — actually send it now."""
    admin_id = call.from_user.id

    if admin_id in broadcast_managers:
        await call.answer(localize("broadcast.already_running"), show_alert=True)
        return

    data = await state.get_data()
    safe_text = data.get("broadcast_text")
    if not safe_text:
        await call.answer(localize("broadcast.warning"), show_alert=True)
        await state.clear()
        return

    # Reserve the slot before any await that could re-enter.
    broadcast_managers[admin_id] = None
    try:
        await _execute_broadcast(admin_id, safe_text, call.message, caller_name(call), bot=call.bot)
    except Exception as e:
        await call.message.edit_text(
            localize("errors.invalid_data"),
            reply_markup=back("send_message")
        )
        await log_audit("broadcast_error", level="ERROR", user_id=admin_id, details=str(e))
    finally:
        broadcast_managers.pop(admin_id, None)
        await state.clear()


@router.callback_query(F.data == "broadcast_cancel_draft", HasPermissionFilter(permission=Permission.BROADCAST))
async def cancel_broadcast_draft_handler(call: CallbackQuery, state: FSMContext):
    """Admin discarded the preview — nothing was sent."""
    await state.clear()
    await call.message.edit_text(
        localize("broadcast.draft_cancelled"),
        reply_markup=back("console"),
    )


@router.callback_query(F.data == "cancel_broadcast", HasPermissionFilter(permission=Permission.BROADCAST))
async def cancel_broadcast_handler(call: CallbackQuery):
    """Cancel the caller's current mailing."""
    manager = broadcast_managers.get(call.from_user.id)
    if manager is not None:
        manager.cancel()
        await call.answer(localize("broadcast.cancel"), show_alert=True)
    else:
        await call.answer(localize("broadcast.warning"), show_alert=True)
