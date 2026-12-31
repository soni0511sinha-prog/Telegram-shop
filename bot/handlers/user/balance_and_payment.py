import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from aiogram import Router, F
from aiogram.types import CallbackQuery, Message, PreCheckoutQuery, SuccessfulPayment
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from bot.database.methods import get_user_referral, buy_item_transaction, process_payment_with_referral, create_pending_payment
from bot.keyboards import back, payment_menu, close, get_payment_choice, topup_amount_keyboard
from bot.logger_mesh import logger
from bot.database.methods.audit import log_audit
from bot.database.methods.cache_utils import safe_create_task
from bot.misc import EnvKeys, ItemPurchaseRequest, validate_telegram_id, validate_money_amount, PaymentRequest
from bot.handlers.other import _any_payment_method_enabled, is_safe_item_name, caller_name
from bot.misc.metrics import get_metrics
from bot.misc.services import CryptoPayAPI, CryptoPayAPIError, send_stars_invoice, send_fiat_invoice
from bot.misc.services.wallet import configured_coins, quote_crypto_amount, format_crypto, find_incoming_payment
from bot.misc.services.admin_notify import notify_admins_about_purchase, admin_contacts_block
from bot.misc.services.invoice import record_and_send_invoice
from bot.misc.services.payment import _minor_units_for, payload_amount
from bot.filters import ValidAmountFilter
from bot.i18n import localize, esc
from bot.states import BalanceStates

router = Router()


async def _notify_referrer_bonus(bot, user_id: int, amount: Decimal | int, payer_name: str, payer_id: int):
    """Send referral bonus notification to the referrer if applicable."""
    referral_id = await get_user_referral(user_id)
    if not referral_id or not EnvKeys.REFERRAL_PERCENT:
        return
    try:
        clamped_percent = min(max(EnvKeys.REFERRAL_PERCENT, 0), 99)
        bonus = (Decimal(clamped_percent) / Decimal(100) * Decimal(amount)).quantize(Decimal("0.01"))
        if bonus > 0:
            await bot.send_message(
                referral_id,
                localize('payments.referral.bonus',
                         amount=bonus, name=esc(payer_name),
                         id=payer_id, currency=EnvKeys.PAY_CURRENCY),
                reply_markup=close()
            )
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        logger.error(f"Failed to send referral notification to user {referral_id}: {e}")


def _quick_amounts() -> list[int]:
    """Preset top-up amounts inside the configured min/max window."""
    presets = [50, 100, 200, 500, 1000, 2000]
    try:
        lo, hi = int(EnvKeys.MIN_AMOUNT), int(EnvKeys.MAX_AMOUNT)
    except (TypeError, ValueError):
        return presets
    return [a for a in presets if lo <= a <= hi] or presets


def _payment_choice_markup():
    return get_payment_choice(wallet_coins=list(configured_coins().keys()))


@router.callback_query(F.data == "replenish_balance")
async def replenish_balance_callback_handler(call: CallbackQuery, state: FSMContext):
    """Offer quick amounts if at least one payment method is enabled."""
    if not _any_payment_method_enabled():
        await call.answer(localize("payments.not_configured"), show_alert=True)
        return

    await call.message.edit_text(
        localize("payments.replenish_prompt", currency=EnvKeys.PAY_CURRENCY),
        reply_markup=topup_amount_keyboard(_quick_amounts(), EnvKeys.PAY_CURRENCY)
    )
    await state.set_state(BalanceStates.waiting_amount)


@router.callback_query(F.data == "topup_custom")
async def topup_custom_amount(call: CallbackQuery, state: FSMContext):
    """Custom amount entry (still in waiting_amount state)."""
    await call.message.edit_text(
        localize("payments.replenish_prompt", currency=EnvKeys.PAY_CURRENCY),
        reply_markup=back('replenish_balance')
    )
    await state.set_state(BalanceStates.waiting_amount)


@router.callback_query(F.data.startswith("topup:"))
async def topup_quick_amount(call: CallbackQuery, state: FSMContext):
    """A preset amount was tapped — straight to payment-method choice."""
    try:
        amount = int(call.data.split(":", 1)[1])
        validated = validate_money_amount(
            str(amount),
            min_amount=Decimal(EnvKeys.MIN_AMOUNT),
            max_amount=Decimal(EnvKeys.MAX_AMOUNT),
        )
    except (ValueError, IndexError):
        await call.answer(localize("payments.replenish_invalid",
                                   min_amount=EnvKeys.MIN_AMOUNT,
                                   max_amount=EnvKeys.MAX_AMOUNT,
                                   currency=EnvKeys.PAY_CURRENCY), show_alert=True)
        return

    await state.update_data(amount=int(validated))
    await call.message.edit_text(
        localize("payments.method_choose"),
        reply_markup=_payment_choice_markup(),
    )
    await state.set_state(BalanceStates.waiting_payment)


@router.message(BalanceStates.waiting_amount, ValidAmountFilter())
async def replenish_balance_amount(message: Message, state: FSMContext):
    """Store amount and show payment methods."""
    try:
        # Validate amount using Pydantic
        amount = validate_money_amount(
            message.text,
            min_amount=Decimal(EnvKeys.MIN_AMOUNT),
            max_amount=Decimal(EnvKeys.MAX_AMOUNT)
        )

        await state.update_data(amount=int(amount))

        await message.answer(
            localize("payments.method_choose"),
            reply_markup=_payment_choice_markup()
        )
        await state.set_state(BalanceStates.waiting_payment)

    except ValueError:
        await message.answer(
            localize("payments.replenish_invalid",
                     min_amount=EnvKeys.MIN_AMOUNT,
                     max_amount=EnvKeys.MAX_AMOUNT,
                     currency=EnvKeys.PAY_CURRENCY),
            reply_markup=back('replenish_balance')
        )


@router.message(BalanceStates.waiting_amount)
async def invalid_amount(message: Message, state: FSMContext):
    """
    Tell user the amount is invalid.
    """
    await message.answer(
        localize("payments.replenish_invalid",
                 min_amount=EnvKeys.MIN_AMOUNT,
                 max_amount=EnvKeys.MAX_AMOUNT,
                 currency=EnvKeys.PAY_CURRENCY),
        reply_markup=back('replenish_balance')
    )


@router.callback_query(
    BalanceStates.waiting_payment,
    F.data.in_(["pay_cryptopay", "pay_stars", "pay_fiat"]) | F.data.startswith("pay_wallet:")
)
async def process_replenish_balance(call: CallbackQuery, state: FSMContext):
    """Create an invoice for the chosen payment method."""
    data = await state.get_data()
    amount = data.get('amount')

    if amount is None:
        await call.answer(localize("payments.session_expired"), show_alert=True)
        await call.message.edit_text(localize("menu.title"), reply_markup=back('back_to_menu'))
        await state.clear()
        return

    # --- Direct wallet payment: show OUR address + exact amount, 10 min ---
    if call.data.startswith("pay_wallet:"):
        coin = call.data.split(":", 1)[1].upper()
        wallet_coin = configured_coins().get(coin)
        if wallet_coin is None:
            await call.answer(localize("wallet.unavailable"), show_alert=True)
            return
        try:
            crypto_amount = quote_crypto_amount(amount, wallet_coin)
        except (ValueError, ArithmeticError):
            await call.answer(localize("wallet.unavailable"), show_alert=True)
            return

        try:
            ttl_seconds = int(EnvKeys.WALLET_PAYMENT_TIME)
        except (TypeError, ValueError):
            ttl_seconds = 600
        if ttl_seconds <= 0:
            ttl_seconds = 600

        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=ttl_seconds)
        external_id = f"wallet-{coin.lower()}-{secrets.token_hex(6)}"
        provider = f"wallet_{coin.lower()}"

        await create_pending_payment(
            provider=provider,
            external_id=external_id,
            user_id=call.from_user.id,
            amount=int(amount),
            currency=EnvKeys.PAY_CURRENCY,
            expires_at=expires_at,
            crypto_amount=crypto_amount,
            crypto_currency=coin,
            wallet_address=wallet_coin.address,
        )
        await state.update_data(
            payment_type="wallet",
            wallet_external_id=external_id,
            wallet_coin=coin,
            wallet_address=wallet_coin.address,
            wallet_crypto_amount=str(crypto_amount),
            wallet_expires_at=expires_at.isoformat(),
            wallet_since_ts=now.timestamp(),
            amount=int(amount),
        )
        await call.message.edit_text(
            localize("wallet.invoice",
                     coin=coin,
                     address=wallet_coin.address,
                     crypto_amount=format_crypto(crypto_amount, coin),
                     amount=int(amount),
                     currency=EnvKeys.PAY_CURRENCY,
                     minutes=max(1, ttl_seconds // 60),
                     button=localize("btn.check_payment")),
            reply_markup=payment_menu(None),
        )
        return

    # Map callback data to provider
    provider_map = {
        "pay_cryptopay": "cryptopay",
        "pay_stars": "stars",
        "pay_fiat": "fiat"
    }
    provider = provider_map.get(call.data)

    try:
        # Validate payment request
        payment_request = PaymentRequest(
            amount=Decimal(amount),
            currency=EnvKeys.PAY_CURRENCY,
            provider=provider
        )

        amount_dec = payment_request.amount
        ttl_seconds = int(EnvKeys.PAYMENT_TIME)

        if call.data == "pay_cryptopay":
            if not EnvKeys.CRYPTO_PAY_TOKEN:
                await call.answer(localize("payments.not_configured"), show_alert=True)
                return

            try:
                crypto = CryptoPayAPI()
                invoice = await crypto.create_invoice(
                    amount=float(amount_dec),
                    expires_in=ttl_seconds,
                    currency=payment_request.currency,
                    accepted_assets="TON,USDT,BTC,ETH",
                    payload=str(call.from_user.id),
                )
            except CryptoPayAPIError as e:
                await log_audit("cryptopay_error", level="ERROR", user_id=call.from_user.id, resource_type="Payment", details=f"[{e.code}] {e.name}")
                await call.answer(localize("payments.crypto.api_error", error=e.name), show_alert=True)
                return
            except Exception as e:
                await log_audit("cryptopay_invoice_fail", level="ERROR", user_id=call.from_user.id, resource_type="Payment", details=str(e))
                await call.answer(localize("payments.crypto.create_fail", error=str(e)), show_alert=True)
                return

            pay_url = invoice.get("mini_app_invoice_url")
            invoice_id = invoice.get("invoice_id")

            await create_pending_payment(
                provider="cryptopay",
                external_id=str(invoice_id),
                user_id=call.from_user.id,
                amount=int(amount_dec),
                currency=payment_request.currency,
            )

            await state.update_data(invoice_id=invoice_id, payment_type="cryptopay")

            await call.message.edit_text(
                localize("payments.invoice.summary",
                         amount=int(amount_dec),
                         minutes=int(ttl_seconds / 60),
                         button=localize("btn.check_payment"),
                         currency=payment_request.currency),
                reply_markup=payment_menu(pay_url)
            )

        elif call.data == "pay_stars":
            if EnvKeys.STARS_PER_VALUE > 0:
                try:
                    await send_stars_invoice(
                        bot=call.message.bot,
                        chat_id=call.from_user.id,
                        amount=int(amount_dec),
                    )
                except Exception as e:
                    await log_audit("stars_invoice_fail", level="ERROR", user_id=call.from_user.id, resource_type="Payment", details=str(e))
                    await call.answer(localize("payments.stars.create_fail", error=str(e)), show_alert=True)
                    return
                await state.clear()
            else:
                await call.answer(localize("payments.not_configured"), show_alert=True)
                return

        elif call.data == "pay_fiat":
            if not EnvKeys.TELEGRAM_PROVIDER_TOKEN:
                await call.answer(localize("payments.not_configured"), show_alert=True)
                return

            try:
                await send_fiat_invoice(
                    bot=call.message.bot,
                    chat_id=call.from_user.id,
                    amount=int(amount_dec),
                )
            except Exception as e:
                await log_audit("fiat_invoice_fail", level="ERROR", user_id=call.from_user.id, resource_type="Payment", details=str(e))
                await call.answer(localize("payments.fiat.create_fail", error=str(e)), show_alert=True)
                return
            await state.clear()

    except Exception as e:
        logger.error(f"Payment processing error: {e}")
        await state.clear()
        await call.answer(localize("errors.something_wrong"), show_alert=True)


@router.callback_query(F.data == "check")
async def checking_payment(call: CallbackQuery, state: FSMContext):
    """
    Check CryptoPay invoice status and credit balance if paid.
    """
    user_id = call.from_user.id
    data = await state.get_data()
    payment_type = data.get("payment_type")

    if not payment_type:
        await call.answer(localize("payments.no_active_invoice"), show_alert=True)
        return

    if payment_type == "wallet":
        coin = (data.get("wallet_coin") or "").upper()
        external_id = data.get("wallet_external_id")
        if not coin or not external_id:
            await call.answer(localize("payments.invoice_not_found"), show_alert=True)
            await state.clear()
            return

        expires_at = None
        raw_expiry = data.get("wallet_expires_at")
        if raw_expiry:
            try:
                expires_at = datetime.fromisoformat(str(raw_expiry))
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
            except ValueError:
                expires_at = None
        if expires_at is not None and datetime.now(timezone.utc) > expires_at:
            await call.answer(localize("wallet.expired"), show_alert=True)
            await state.clear()
            return

        try:
            expected = Decimal(str(data.get("wallet_crypto_amount")))
            fiat_amount = Decimal(str(data.get("amount") or "0"))
        except Exception:
            await call.answer(localize("payments.unable_determine_amount"), show_alert=True)
            return
        if expected <= 0 or fiat_amount <= 0:
            await call.answer(localize("payments.unable_determine_amount"), show_alert=True)
            return

        tx_id = await find_incoming_payment(
            coin,
            data.get("wallet_address") or "",
            expected,
            since_ts=data.get("wallet_since_ts"),
        )
        if not tx_id:
            await call.answer(localize("wallet.not_confirmed_yet"))
            return

        provider = f"wallet_{coin.lower()}"
        success, error_msg = await process_payment_with_referral(
            user_id=user_id,
            amount=fiat_amount,
            provider=provider,
            external_id=external_id,
            referral_percent=EnvKeys.REFERRAL_PERCENT,
        )
        if not success:
            if error_msg == "already_processed":
                await call.answer(localize("payments.already_processed"), show_alert=True)
            else:
                await call.answer(localize("errors.general_error", e=error_msg), show_alert=True)
            return

        metrics = get_metrics()
        if metrics:
            metrics.track_event("payment", user_id, {"amount": fiat_amount, "provider": provider})

        await _notify_referrer_bonus(call.bot, user_id, fiat_amount, call.from_user.first_name, call.from_user.id)

        await call.message.edit_text(
            localize("payments.topped_simple",
                     amount=fiat_amount,
                     currency=EnvKeys.PAY_CURRENCY),
            reply_markup=back('profile'),
        )
        await state.clear()
        safe_create_task(log_audit(
            "balance_replenish",
            user_id=user_id,
            resource_type="Payment",
            details=f"name={caller_name(call)}, amount={fiat_amount} {EnvKeys.PAY_CURRENCY}, provider={provider}",
        ))
        return

    if payment_type == "cryptopay":
        invoice_id = data.get("invoice_id")
        if not invoice_id:
            await call.answer(localize("payments.invoice_not_found"), show_alert=True)
            await state.clear()
            return

        try:
            crypto = CryptoPayAPI()
            info = await crypto.get_invoice(invoice_id)
        except CryptoPayAPIError as e:
            await log_audit("cryptopay_check_error", level="ERROR", user_id=user_id, resource_type="Payment", details=f"[{e.code}] {e.name}")
            await call.answer(localize("payments.crypto.api_error", error=e.name), show_alert=True)
            return
        except Exception as e:
            await log_audit("cryptopay_get_fail", level="ERROR", user_id=user_id, resource_type="Payment", details=str(e))
            await call.answer(localize("payments.crypto.check_fail", error=str(e)), show_alert=True)
            return

        status = info.get("status")
        if status == "paid":
            balance_amount = Decimal(str(info.get("amount", "0"))).quantize(Decimal("0.01"))

            if balance_amount <= 0:
                await call.answer(localize("payments.unable_determine_amount"), show_alert=True)
                return

            # Use transactional payment processing
            success, error_msg = await process_payment_with_referral(
                user_id=user_id,
                amount=balance_amount,
                provider="cryptopay",
                external_id=str(invoice_id),
                referral_percent=EnvKeys.REFERRAL_PERCENT
            )

            if not success:
                if error_msg == "already_processed":
                    await call.answer(localize("payments.already_processed"), show_alert=True)
                else:
                    await call.answer(localize("errors.general_error", e=error_msg), show_alert=True)
                return

            metrics = get_metrics()
            if metrics:
                metrics.track_event("payment", user_id, {"amount": balance_amount, "provider": "cryptopay"})

            # Send a notification to the referrer
            await _notify_referrer_bonus(call.bot, user_id, balance_amount, call.from_user.first_name, call.from_user.id)

            await call.message.edit_text(
                localize("payments.topped_simple",
                         amount=balance_amount,
                         currency=EnvKeys.PAY_CURRENCY),
                reply_markup=back('profile')
            )
            await state.clear()

            safe_create_task(log_audit(
                "balance_replenish",
                user_id=user_id,
                resource_type="Payment",
                details=f"name={caller_name(call)}, amount={balance_amount} {EnvKeys.PAY_CURRENCY}, provider=cryptopay",
            ))

        elif status == "active":
            await call.answer(localize("payments.not_paid_yet"))
        else:
            await call.answer(localize("payments.expired"), show_alert=True)


@router.pre_checkout_query()
async def pre_checkout_handler(query: PreCheckoutQuery):
    """Validate the payment before Telegram processes it."""
    try:
        payload = json.loads(query.invoice_payload or "{}")
    except Exception:
        await query.answer(ok=False, error_message="Invalid payload")
        return

    amount = payload_amount(payload)
    if amount <= 0:
        await query.answer(ok=False, error_message="Invalid amount")
        return

    if amount < int(EnvKeys.MIN_AMOUNT):
        await query.answer(ok=False, error_message="Amount below minimum")
        return

    if amount > int(EnvKeys.MAX_AMOUNT):
        await query.answer(ok=False, error_message="Amount exceeds maximum")
        return

    await query.answer(ok=True)


@router.message(F.successful_payment)
async def successful_payment_handler(message: Message):
    """
    Handle successful payment:
    - XTR (Stars): total_amount is ⭐. take CURRENCY from payload (amount) or convert ⭐ → CURRENCY.
    - Fiat: total_amount is minor units; divide by 100 (or 1 for JPY/KRW).
    """
    sp: SuccessfulPayment = message.successful_payment
    user_id = message.from_user.id

    payload = {}
    try:
        if sp.invoice_payload:
            payload = json.loads(sp.invoice_payload)
    except Exception:
        payload = {}

    amount = payload_amount(payload)

    if amount <= 0:
        if sp.currency == "XTR":
            # Stars, no usable payload: reverse the conversion as a last resort.
            amount = int(
                (Decimal(int(sp.total_amount)) / Decimal(str(EnvKeys.STARS_PER_VALUE)))
                .to_integral_value(rounding=ROUND_HALF_UP)
            )
        else:
            # Fiat: total_amount is exact in minor units, so this is lossless.
            currency = sp.currency.upper()
            multiplier = _minor_units_for(currency)
            amount = int(Decimal(sp.total_amount) / Decimal(multiplier))

    if amount <= 0:
        await message.answer(localize("payments.unable_determine_amount"), reply_markup=close())
        return

    # Idempotence
    provider = "telegram" if sp.currency != "XTR" else "stars"
    external_id = sp.telegram_payment_charge_id or sp.provider_payment_charge_id
    if not external_id:
        digest = hashlib.sha256(
            f"{provider}|{user_id}|{sp.currency}|{sp.total_amount}|{sp.invoice_payload or ''}".encode()
        ).hexdigest()
        external_id = f"{provider}:fallback:{digest[:32]}"
        logger.warning(
            "successful_payment without a charge id for user %s (%s %s); "
            "falling back to a derived idempotency key %s",
            user_id, sp.total_amount, sp.currency, external_id,
        )

    success, error_msg = await process_payment_with_referral(
        user_id=user_id,
        amount=Decimal(amount),
        provider=provider,
        external_id=external_id,
        referral_percent=EnvKeys.REFERRAL_PERCENT
    )

    if not success:
        if error_msg == "already_processed":
            await message.answer(localize("payments.already_processed"), reply_markup=close())
        else:
            await message.answer(localize("payments.processing_error"), reply_markup=close())
        return

    # Sending notification to referrer
    await _notify_referrer_bonus(message.bot, user_id, amount, message.from_user.first_name, message.from_user.id)

    metrics = get_metrics()
    if metrics:
        metrics.track_event("payment", user_id, {"amount": amount, "provider": provider})

    suffix = localize("payments.success_suffix.stars") if sp.currency == "XTR" else localize(
        "payments.success_suffix.tg")
    await message.answer(
        localize('payments.topped_with_suffix', amount=amount, suffix=suffix, currency=EnvKeys.PAY_CURRENCY),
        reply_markup=back('profile')
    )

    safe_create_task(log_audit(
        "balance_replenish",
        user_id=user_id,
        resource_type="Payment",
        details=f"name={caller_name(message)}, amount={amount} {EnvKeys.PAY_CURRENCY}, provider={suffix}",
    ))


@router.callback_query(F.data == "buy_item")
async def buy_item_callback_handler(call: CallbackQuery, state: FSMContext):
    """Processing the purchase of goods with full transactional security."""
    try:
        # Get item name from state (stored when viewing item info)
        data = await state.get_data()
        raw_item_name = data.get('csrf_item')

        if not raw_item_name:
            await call.answer(localize("middleware.security.invalid_csrf"), show_alert=True)
            return

        metrics = get_metrics()

        # Validation via Pydantic
        purchase_request = ItemPurchaseRequest(
            item_name=raw_item_name,
            user_id=call.from_user.id
        )

        # Additional check for SQL injection
        if not is_safe_item_name(purchase_request.item_name):
            await call.answer(
                localize("errors.invalid_item_name"),
                show_alert=True
            )
            await log_audit("suspicious_item_name", level="WARNING", user_id=call.from_user.id, resource_type="Item", details=raw_item_name)
            return

        # User_id validation
        try:
            user_id = validate_telegram_id(call.from_user.id)
        except ValueError:
            await call.answer(localize("errors.invalid_user"), show_alert=True)
            return

        # Show the processing indicator
        await call.answer(localize("shop.purchase.processing"))

        # Get promo code from state if applied
        promo_code = data.get('applied_promo')

        # Execute a transactional purchase
        success, message, purchase_data = await buy_item_transaction(
            user_id,
            purchase_request.item_name,
            promo_code=promo_code,
        )

        if not success:
            # Error handling
            error_messages = {
                "user_not_found": "shop.purchase.fail.user_not_found",
                "item_not_found": "shop.item.not_found",
                "insufficient_funds": "shop.insufficient_funds",
                "out_of_stock": "shop.out_of_stock",
                "promo_invalid": "promo.not_found",
                "promo_expired": "promo.expired",
                "promo_max_uses": "promo.max_uses_reached",
                "promo_already_used": "promo.already_used",
                "promo_wrong_item": "promo.wrong_item",
                "promo_wrong_category": "promo.wrong_category",
            }

            error_text = localize(
                error_messages.get(message, "shop.purchase.fail.general"),
                message=message
            )

            await call.message.edit_text(
                error_text,
                reply_markup=back('back_to_item')
            )

            if message not in error_messages:
                await log_audit("purchase_error", level="ERROR", user_id=user_id, resource_type="Item", resource_id=purchase_request.item_name, details=message)
            return

        # Successful purchase - sanitize the output

        if metrics:
            metrics.track_event("purchase", call.from_user.id, {
                "item": purchase_request.item_name,
                "price": purchase_data['price']
            })
            metrics.track_conversion("purchase_funnel", "purchase", call.from_user.id)

        # Escaped, never "sanitized": a delivered value is data the buyer copies
        # verbatim, so a key that happens to contain <b> must show as <b>.
        safe_value = esc(purchase_data['value'])
        username = esc(call.from_user.username or call.from_user.first_name)

        # The promo was consumed by this purchase
        await state.update_data(applied_promo=None)

        from bot.keyboards.inline import simple_buttons
        buttons = [
            (f"📦 {purchase_data['item_name']}", f"bought-item:{purchase_data['bought_id']}:back_to_item"),
            (localize("btn.back"), "back_to_item"),
        ]

        admins_block = await admin_contacts_block(call.bot, exclude_id=user_id)

        await call.message.edit_text(
            localize(
                'shop.purchase.receipt',
                item_name=esc(purchase_data['item_name']),
                price=purchase_data['price'],
                unique_id=purchase_data['unique_id'],
                datetime=purchase_data['bought_datetime'],
                username=username,
                user_id=call.from_user.id,
                value=safe_value,
                currency=EnvKeys.PAY_CURRENCY,
            ) + admins_block,
            parse_mode='HTML',
            reply_markup=simple_buttons(buttons),
        )

        # Automatic invoice: store the receipt and DM the buyer its PDF.
        # Never raises, so it cannot fail a purchase that already succeeded.
        await record_and_send_invoice(
            call.bot,
            user_id=user_id,
            buyer_name=call.from_user.first_name or "",
            buyer_username=call.from_user.username,
            items=[{
                "name": purchase_data['item_name'],
                "price": purchase_data['price'],
                "quantity": 1,
                "values": [purchase_data['value']],
                "unique_ids": [purchase_data['unique_id']],
            }],
            total=purchase_data['price'],
            currency=EnvKeys.PAY_CURRENCY,
            payment_method="balance",
        )

        # DM every admin about the sale (buyer/site admins excluded inside).
        safe_create_task(notify_admins_about_purchase(
            call.bot,
            buyer_id=user_id,
            buyer_name=call.from_user.first_name or "",
            buyer_username=call.from_user.username,
            items=[{
                "name": purchase_data['item_name'],
                "price": purchase_data['price'],
                "unique_id": purchase_data['unique_id'],
                "quantity": 1,
            }],
            total=purchase_data['price'],
        ))

        safe_create_task(log_audit(
            "purchase",
            user_id=user_id,
            resource_type="Item",
            resource_id=purchase_request.item_name[:100],
            details=(
                f"name={caller_name(call)[:50]}, "
                f"price={purchase_data['price']} {EnvKeys.PAY_CURRENCY}, "
                f"unique_id={purchase_data['unique_id']}"
            ),
        ))

    except Exception as e:
        logger.error(f"Critical error in purchase handler: {e}")
        await call.answer(
            localize("errors.something_wrong"),
            show_alert=True
        )
