"""Invoice persistence: one row per successful purchase.

Rows are returned as plain dicts (snapshots) so callers never touch ORM
objects outside a session: {"id", "user_id", "items", "total" (str),
"currency", "payment_method", "status", "created_at"}.
"""
from decimal import Decimal

from sqlalchemy import select

from bot.database import Database
from bot.database.models.main import Invoice

__all__ = ["create_invoice", "get_user_invoices", "get_invoice_for_user"]


def _normalize_items(items: list[dict]) -> list[dict]:
    """Coerce purchase lines into the JSON snapshot stored on the invoice."""
    normalized = []
    for line in items or []:
        normalized.append({
            "name": str(line.get("name") or ""),
            "price": str(Decimal(str(line.get("price", 0)))),
            "quantity": int(line.get("quantity", 1) or 1),
            "values": [str(v) for v in (line.get("values") or []) if v is not None],
            "unique_ids": [u for u in (line.get("unique_ids") or []) if u is not None],
        })
    return normalized


def _snapshot(inv: Invoice) -> dict:
    return {
        "id": inv.id,
        "user_id": inv.user_id,
        "items": inv.items or [],
        "total": str(inv.total),
        "currency": inv.currency,
        "payment_method": inv.payment_method,
        "status": inv.status,
        "created_at": inv.created_at,
    }


async def create_invoice(
        user_id: int,
        items: list[dict],
        total,
        currency: str = "INR",
        payment_method: str = "balance",
        status: str = "paid",
) -> dict | None:
    """Store one purchase invoice; return its snapshot (with id), or None."""
    async with Database().session() as s:
        inv = Invoice(
            user_id=user_id,
            items=_normalize_items(items),
            total=Decimal(str(total)),
            currency=(currency or "INR").upper(),
            payment_method=payment_method,
            status=status,
        )
        s.add(inv)
        await s.flush()
        await s.refresh(inv)
        return _snapshot(inv)


async def get_user_invoices(user_id: int, limit: int = 10) -> list[dict]:
    """The buyer's most recent invoices, newest first."""
    async with Database().session() as s:
        rows = (await s.execute(
            select(Invoice)
            .where(Invoice.user_id == user_id)
            .order_by(Invoice.created_at.desc(), Invoice.id.desc())
            .limit(limit)
        )).scalars().all()
        return [_snapshot(r) for r in rows]


async def get_invoice_for_user(invoice_id: int, user_id: int) -> dict | None:
    """One invoice, only if it belongs to this buyer."""
    async with Database().session() as s:
        inv = (await s.execute(
            select(Invoice).where(
                Invoice.id == invoice_id, Invoice.user_id == user_id)
        )).scalar_one_or_none()
        return _snapshot(inv) if inv else None
