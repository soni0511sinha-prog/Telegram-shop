import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update, text

logger = logging.getLogger(__name__)


class RecoveryManager:
    """Disaster Recovery Manager — payment recovery and health monitoring"""

    PENDING_PAYMENT_INTERVAL = 300
    HEALTH_CHECK_INTERVAL = 60
    ERROR_BACKOFF = 30

    def __init__(self, bot):
        self.bot = bot
        self.recovery_tasks = []
        self.running = False

    async def start(self):
        """Starting the recovery system"""
        logger.info("Starting recovery manager...")
        self.running = True

        self.recovery_tasks.append(asyncio.create_task(
            self._run_periodically(self.recover_pending_payments, self.PENDING_PAYMENT_INTERVAL)
        ))

        self.recovery_tasks.append(asyncio.create_task(
            self._run_periodically(self.periodic_health_check, self.HEALTH_CHECK_INTERVAL)
        ))

    async def stop(self):
        """Stopping the recovery system"""
        self.running = False
        for task in self.recovery_tasks:
            task.cancel()
        await asyncio.gather(*self.recovery_tasks, return_exceptions=True)
        logger.info("Recovery manager stopped")

    async def _run_periodically(self, step, interval: int):
        """Run one pass of `step` every `interval` seconds until stopped"""
        while self.running:
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(
                    "Recovery task %s failed: %s",
                    getattr(step, "__name__", step), e, exc_info=True,
                )
                await asyncio.sleep(self.ERROR_BACKOFF)
                continue
            await asyncio.sleep(interval)

    async def recover_pending_payments(self):
        """One sweep over CryptoPay payments left pending for over an hour,
        plus direct-wallet pending payments (auto-credit / expire)."""
        from bot.database import Database
        from bot.database.models import Payments

        payment_copies = []
        async with Database().session() as s:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
            result = await s.execute(
                select(Payments).where(
                    Payments.status == "pending",
                    Payments.created_at < cutoff,
                    Payments.provider == "cryptopay"
                )
            )
            for p in result.scalars().all():
                payment_copies.append({
                    'id': p.id,
                    'provider': p.provider,
                    'external_id': p.external_id,
                    'user_id': p.user_id,
                    'amount': p.amount,
                    'currency': p.currency,
                })

        for pc in payment_copies:
            await self._check_and_process_payment(pc)

        await self._recover_wallet_payments()

    async def _recover_wallet_payments(self):
        """Auto-credit wallet invoices paid on-chain but never 'checked',
        and expire wallet invoices past their 10-minute window."""
        from bot.database import Database
        from bot.database.models import Payments
        from bot.database.methods.transactions import process_payment_with_referral
        from bot.misc import EnvKeys
        from bot.misc.services.wallet import find_incoming_payment
        from bot.i18n import localize

        now = datetime.now(timezone.utc)
        copies = []
        async with Database().session() as s:
            result = await s.execute(
                select(Payments).where(
                    Payments.status == "pending",
                    Payments.expires_at.is_not(None),
                )
            )
            for p in result.scalars().all():
                if not (p.provider or "").startswith("wallet_"):
                    continue
                copies.append({
                    "id": p.id, "provider": p.provider, "external_id": p.external_id,
                    "user_id": p.user_id, "amount": p.amount, "currency": p.currency,
                    "expires_at": p.expires_at, "crypto_amount": p.crypto_amount,
                    "crypto_currency": p.crypto_currency, "wallet_address": p.wallet_address,
                    "created_at": p.created_at,
                })

        for pc in copies:
            expires_at = pc["expires_at"]
            if expires_at is not None and getattr(expires_at, "tzinfo", None) is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            created_at = pc["created_at"]
            if created_at is not None and getattr(created_at, "tzinfo", None) is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            # Only look back a short window: an invoice nobody paid within
            # ~2h of creation is dead, exact-amount match or not.
            if created_at is not None and created_at < now - timedelta(hours=2):
                await self._mark_payment_failed(pc["id"], status="expired")
                continue
            if not pc["crypto_amount"] or not pc["crypto_currency"] or not pc["wallet_address"]:
                continue
            since_ts = created_at.timestamp() - 120 if created_at else None
            tx_id = await find_incoming_payment(
                pc["crypto_currency"], pc["wallet_address"], pc["crypto_amount"], since_ts=since_ts,
            )
            if tx_id:
                success, _ = await process_payment_with_referral(
                    user_id=pc["user_id"], amount=pc["amount"], provider=pc["provider"],
                    external_id=pc["external_id"], referral_percent=EnvKeys.REFERRAL_PERCENT,
                )
                if success:
                    logger.info("Recovered wallet payment %s (%s)", pc["external_id"], tx_id)
                    try:
                        await self.bot.send_message(
                            pc["user_id"],
                            localize("payments.topped_simple", amount=pc["amount"], currency=pc["currency"]),
                        )
                    except Exception as e:
                        logger.error(f"Failed to notify user {pc['user_id']}: {e}")
                continue
            if expires_at is not None and now > expires_at:
                await self._mark_payment_failed(pc["id"], status="expired")

    async def _check_and_process_payment(self, payment):
        """Verification and processing of a specific payment.

        Args:
            payment: dict with keys id, provider, external_id, user_id, amount, currency
        """
        from bot.database.methods.transactions import process_payment_with_referral
        from bot.misc import EnvKeys
        from bot.misc.services.payment import CryptoPayAPI
        from bot.i18n import localize

        p_id = payment['id'] if isinstance(payment, dict) else payment.id
        p_provider = payment['provider'] if isinstance(payment, dict) else payment.provider
        p_external_id = payment['external_id'] if isinstance(payment, dict) else payment.external_id
        p_user_id = payment['user_id'] if isinstance(payment, dict) else payment.user_id
        p_amount = payment['amount'] if isinstance(payment, dict) else payment.amount
        p_currency = payment['currency'] if isinstance(payment, dict) else payment.currency

        try:
            if p_provider == "cryptopay" and EnvKeys.CRYPTO_PAY_TOKEN:
                crypto = CryptoPayAPI()
                info = await crypto.get_invoice(p_external_id)

                if info.get("status") == "paid":
                    success, _ = await process_payment_with_referral(
                        user_id=p_user_id,
                        amount=p_amount,
                        provider=p_provider,
                        external_id=p_external_id,
                        referral_percent=EnvKeys.REFERRAL_PERCENT
                    )

                    if success:
                        logger.info(f"Recovered payment {p_external_id}")
                        try:
                            await self.bot.send_message(
                                p_user_id,
                                localize("payments.topped_simple", amount=p_amount, currency=p_currency)
                            )
                        except Exception as e:
                            logger.error(f"Failed to notify user {p_user_id}: {e}")

                elif info.get("status") in ["expired", "failed"]:
                    await self._mark_payment_failed(p_id)

        except Exception as e:
            logger.error(f"Error processing payment {p_id}: {e}")

    async def _mark_payment_failed(self, payment_id: int, status: str = "failed"):
        """Mark payment with the given terminal status (failed/expired)."""
        from bot.database import Database
        from bot.database.models import Payments

        async with Database().session() as s:
            await s.execute(
                update(Payments).where(Payments.id == payment_id).values(status=status)
            )

    async def periodic_health_check(self):
        """One DB + cache health probe"""
        from bot.database import Database

        async with Database().session() as s:
            await s.execute(text("SELECT 1"))

        from bot.misc.caching.cache import get_cache_manager
        cache = get_cache_manager()
        if cache:
            await cache.check_health()
            await cache.set("health:check", "ok", ttl=60)

        logger.debug("Health check passed: DB and cache are alive")
