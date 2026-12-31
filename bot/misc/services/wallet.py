"""Direct crypto-wallet payments with automatic detection.

The buyer sends crypto to the shop's OWN wallet address. The bot:

1. Quotes an exact amount in the chosen coin (fiat / rate), plus a tiny
   unique random suffix so this buyer's payment can be told apart from
   everyone else's transfers to the same shared address.
2. Stores a pending ``Payments`` row expiring in ``WALLET_PAYMENT_TIME``
   seconds (10 minutes by default).
3. On "Check payment" (and in the recovery sweep) looks the transfer up on
   the coin's public explorer API and credits the fiat amount — fully
   automatic, no screenshot / manual confirm needed.

Coins: USDT (TRC20), BTC, ETH (needs ``ETHERSCAN_API_KEY`` for the
auto-check), TON (native). A coin is offered only when its address AND
rate are configured (see ``EnvKeys.wallet_coins``).

Amount matching is EXACT (after scaling the explorer's smallest unit back
to the coin): a buyer who sends a different amount is not credited to this
invoice. That is deliberate — with a shared deposit address, paying the
wrong amount cannot be safely auto-attributed.
"""
from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN

import aiohttp

from bot.misc import EnvKeys

logger = logging.getLogger(__name__)

# Smallest-unit decimals per coin (USDT-TRC20 has 6, BTC 8, ETH/TON 18;
# USDT suffixes are kept at 6dp so the quoted amount stays payable).
COIN_DECIMALS = {"USDT": 6, "BTC": 8, "ETH": 8, "TON": 6}

_TIMEOUT = aiohttp.ClientTimeout(total=20)


@dataclass(frozen=True)
class WalletCoin:
    coin: str
    address: str
    rate: Decimal  # PAY_CURRENCY units per 1 coin
    decimals: int


def configured_coins() -> dict[str, WalletCoin]:
    """Coins the shop currently accepts for direct wallet payments."""
    try:
        raw = EnvKeys.wallet_coins()
    except Exception as e:  # a broken rate must disable wallets, not crash checkout
        logger.warning("wallet_coins() failed: %s", e)
        return {}
    coins: dict[str, WalletCoin] = {}
    for coin, (address, rate) in (raw or {}).items():
        coins[coin] = WalletCoin(
            coin=coin,
            address=str(address),
            rate=Decimal(str(rate)),
            decimals=COIN_DECIMALS.get(coin, 6),
        )
    return coins


def quote_crypto_amount(fiat_amount, wallet_coin: WalletCoin, unique: bool = True) -> Decimal:
    """Exact crypto amount for ``fiat_amount`` (with a unique suffix).

    The suffix (1..999 of the coin's smallest *displayed* unit) makes each
    invoice's amount unique for a few minutes, which is how the explorer
    lookup attributes a transfer to the right buyer on a shared address.
    """
    quant = Decimal(1).scaleb(-wallet_coin.decimals)
    base = (Decimal(str(fiat_amount)) / wallet_coin.rate).quantize(quant, rounding=ROUND_DOWN)
    if base <= 0:
        raise ValueError("amount too small for this coin's rate")
    if unique:
        suffix = Decimal(secrets.randbelow(999) + 1) * quant
        base = (base + suffix).quantize(quant)
    return base


def format_crypto(amount: Decimal, coin: str) -> str:
    """Render an amount without trailing zeros or float noise."""
    decimals = COIN_DECIMALS.get(coin, 6)
    text = f"{Decimal(amount):.{decimals}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


# ---------------------------------------------------------------------------
# Explorer payload parsers (pure functions — unit-tested without network)
# Each returns the transaction id of a matching incoming transfer or None.
# ---------------------------------------------------------------------------

def _scaled(value: int, decimals: int) -> Decimal:
    return (Decimal(int(value)) / (Decimal(10) ** decimals))


def parse_trc20_transfers(payload: dict, address: str, expected: Decimal) -> str | None:
    """TronGrid ``/transactions/trc20`` payload → matching USDT tx id."""
    for tx in (payload or {}).get("data") or []:
        info = tx.get("token_info") or {}
        if (info.get("symbol") or "").upper() != "USDT":
            continue
        if (tx.get("to") or "") != address:
            continue
        if (tx.get("from") or "") == address:
            continue  # outgoing transfer of our own
        try:
            amount = _scaled(int(tx.get("value", "0")), 6)
        except (TypeError, ValueError):
            continue
        if amount == expected:
            return tx.get("transaction_id") or "trc20-transfer"
    return None


def parse_btc_txs(payload: list, address: str, expected: Decimal) -> str | None:
    """Blockstream address txs → matching confirmed BTC tx id."""
    for tx in payload or []:
        if not (tx.get("status") or {}).get("confirmed"):
            continue  # unconfirmed BTC can still double-spend; wait for 1 conf
        received = Decimal(0)
        for vout in tx.get("vout") or []:
            if vout.get("scriptpubkey_address") == address and vout.get("value") is not None:
                received += _scaled(int(vout["value"]), 8)
        spent = any(
            (vin.get("prevout") or {}).get("scriptpubkey_address") == address
            for vin in tx.get("vin") or []
        )
        if not spent and received == expected and received > 0:
            return tx.get("txid")
    return None


def parse_ton_txs(payload: dict, address: str, expected: Decimal) -> str | None:
    """Toncenter v2 transactions → matching native TON tx id."""
    result = (payload or {}).get("result") or []
    for tx in result:
        in_msg = tx.get("in_msg") or {}
        source = in_msg.get("source") or ""
        if not source or source == address:
            continue
        try:
            amount = _scaled(int(in_msg.get("value", "0")), 9)
        except (TypeError, ValueError):
            continue
        # TON amounts are quoted at 6dp by quote_crypto_amount; compare at
        # that precision so a 1.0050001 TON transfer does not sneak in.
        if amount.quantize(Decimal("0.000001")) == expected:
            return tx.get("hash") or "ton-transfer"
    return None


def parse_eth_txs(payload: dict, address: str, expected: Decimal) -> str | None:
    """Etherscan ``txlist`` payload → matching ETH tx id (>=1 confirmation)."""
    if str((payload or {}).get("status")) != "1":
        return None
    for tx in (payload or {}).get("result") or []:
        if (tx.get("to") or "").lower() != address.lower():
            continue
        if (tx.get("from") or "").lower() == address.lower():
            continue
        try:
            if int(tx.get("confirmations", 0)) < 1:
                continue
            amount = _scaled(int(tx.get("value", "0")), 18)
        except (TypeError, ValueError):
            continue
        if amount.quantize(Decimal("0.00000001")) == expected:
            return tx.get("hash")
    return None


# ---------------------------------------------------------------------------
# Explorer lookups (thin network wrappers around the parsers above)
# ---------------------------------------------------------------------------

async def _get_json(url: str, params: dict | None = None, headers: dict | None = None):
    async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
        async with session.get(url, params=params, headers=headers) as resp:
            resp.raise_for_status()
            return await resp.json()


async def find_incoming_payment(
        coin: str, address: str, expected: Decimal, since_ts: float | None = None
) -> str | None:
    """Return the tx id if an exact-amount transfer arrived, else None.

    ``since_ts`` (unix seconds) limits the look-back window; parsers then
    only consider recent txs, so a payment from last week at the same
    amount cannot be replayed against a new invoice.
    """
    try:
        if coin == "USDT":  # TRC20 on Tron
            params: dict = {"only_to": "true", "limit": 50}
            if since_ts:
                params["min_timestamp"] = int(since_ts * 1000)
            headers = {}
            if getattr(EnvKeys, "TRONGRID_API_KEY", ""):
                headers["TRON-PRO-API-KEY"] = EnvKeys.TRONGRID_API_KEY
            payload = await _get_json(
                f"https://api.trongrid.io/v1/accounts/{address}/transactions/trc20",
                params=params, headers=headers,
            )
            return parse_trc20_transfers(payload, address, expected)

        if coin == "BTC":
            payload = await _get_json(f"https://blockstream.info/api/address/{address}/txs")
            return parse_btc_txs(payload, address, expected)

        if coin == "TON":
            payload = await _get_json(
                "https://toncenter.com/api/v2/getTransactions",
                params={"address": address, "limit": 50},
            )
            return parse_ton_txs(payload, address, expected)

        if coin == "ETH":
            api_key = getattr(EnvKeys, "ETHERSCAN_API_KEY", "")
            if not api_key:
                logger.warning("ETH wallet auto-check needs ETHERSCAN_API_KEY; cannot verify")
                return None
            payload = await _get_json(
                "https://api.etherscan.io/api",
                params={
                    "module": "account", "action": "txlist", "address": address,
                    "sort": "desc", "page": 1, "offset": 50, "apikey": api_key,
                },
            )
            return parse_eth_txs(payload, address, expected)
    except Exception as e:
        logger.warning("wallet explorer lookup failed for %s: %s", coin, e)
        return None
    return None
