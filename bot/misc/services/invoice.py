"""Purchase invoices: a PDF receipt for every successful buy.

- ``record_and_send_invoice`` — call AFTER a successful single-buy or cart
  checkout. Stores the invoice row (see bot.database.methods.invoice) and
  sends the buyer a PDF document. Never raises: the purchase has already
  succeeded by the time this runs, so an invoice failure must only be
  logged, never surfaced to the buyer.
- ``send_invoice_document`` — (re-)sends the PDF for an existing invoice
  (the "My Invoices" menu).
- ``build_invoice_pdf`` — pure PDF rendering from an invoice snapshot dict.

PDFs use fpdf2 core fonts (helvetica/courier), so text is sanitized to
latin-1 first: emoji are dropped and ₹ becomes "Rs. ".
"""
from __future__ import annotations

import datetime
from decimal import Decimal, InvalidOperation

from aiogram.types import BufferedInputFile

from bot.i18n import localize
from bot.logger_mesh import logger
from bot.misc import EnvKeys

__all__ = [
    "invoice_number", "format_money", "clean_pdf_text", "build_invoice_pdf",
    "send_invoice_document", "record_and_send_invoice",
]

_REPLACEMENTS = {
    "₹": "Rs. ",
    "–": "-", "—": "-", "•": "-", "·": "-", "×": "x", "→": "->",
    "★": "", "…": "...",
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
}


def invoice_number(invoice_id: int) -> str:
    """Human invoice number from the id, e.g. ``LB-000123`` for LootBazaar."""
    name = str(EnvKeys.SHOP_NAME or "")
    words = [w for w in name.replace("-", " ").replace("_", " ").split() if w]
    if len(words) == 1 and len(words[0]) > 2 and any(c.isupper() for c in words[0][1:]):
        # CamelCase brand ("LootBazaar") -> initials of each humps ("LB").
        humps = [w for w in "".join(
            f" {c}" if c.isupper() and i else c for i, c in enumerate(words[0])
        ).split() if w]
        prefix = "".join(w[0].upper() for w in humps)
    elif len(words) >= 2:
        prefix = "".join(w[0].upper() for w in words)
    else:
        prefix = "".join(ch for ch in name.upper() if ch.isalnum())
    return f"{prefix[:3] or 'INV'}-{int(invoice_id):06d}"


def format_money(amount, currency: str = "INR") -> str:
    """``Rs. 349.30`` for INR, ``USD 12.00`` for anything else."""
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, ValueError, TypeError):
        value = Decimal(0)
    cur = (currency or "INR").upper()
    prefix = "Rs. " if cur == "INR" else f"{cur} "
    return f"{prefix}{value:,.2f}"


def clean_pdf_text(text, collapse: bool = True) -> str:
    """Make text safe for fpdf2 core fonts (latin-1 only, no emoji)."""
    s = str(text or "")
    for src, dst in _REPLACEMENTS.items():
        s = s.replace(src, dst)
    s = s.encode("latin-1", "ignore").decode("latin-1")
    if collapse:
        s = " ".join(s.split())
    return s.strip()


def _as_text(value) -> str:
    """Telegram user fields from mocks/None must degrade to empty strings."""
    return value if isinstance(value, str) else ""


def _format_date(value) -> str:
    dt = value
    if isinstance(dt, str):
        try:
            dt = datetime.datetime.fromisoformat(dt)
        except ValueError:
            return clean_pdf_text(dt)
    if isinstance(dt, datetime.datetime):
        text = dt.strftime("%d %b %Y, %H:%M")
        return text + (" UTC" if dt.tzinfo else "")
    return ""


def build_invoice_pdf(invoice: dict, buyer_name: str = "", buyer_username: str = "") -> bytes:
    """Render one invoice snapshot to PDF bytes."""
    from fpdf import FPDF

    shop = clean_pdf_text(EnvKeys.SHOP_NAME) or "LootBazaar"
    number = invoice_number(invoice.get("id") or 0)
    currency = invoice.get("currency") or "INR"
    items = invoice.get("items") or []

    pdf = FPDF()
    pdf.set_auto_page_break(True, margin=18)
    pdf.add_page()

    # Header: shop brand left, INVOICE right.
    pdf.set_font("helvetica", "B", 22)
    pdf.cell(110, 12, shop)
    pdf.set_font("helvetica", "B", 16)
    pdf.cell(0, 12, "INVOICE", new_x="LMARGIN", new_y="NEXT", align="R")
    pdf.set_draw_color(30, 30, 30)
    pdf.set_line_width(0.6)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
    pdf.ln(6)

    # Meta block.
    pdf.set_font("helvetica", "", 11)
    pdf.cell(45, 6, "Invoice no:")
    pdf.set_font("helvetica", "B", 11)
    pdf.cell(0, 6, number, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("helvetica", "", 11)
    pdf.cell(45, 6, "Date:")
    pdf.cell(0, 6, _format_date(invoice.get("created_at")), new_x="LMARGIN", new_y="NEXT")
    pdf.cell(45, 6, "Billed to:")
    billed = _as_text(buyer_name)
    username = _as_text(buyer_username).lstrip("@")
    if username:
        billed = f"{billed} (@{username})" if billed else f"@{username}"
    if invoice.get("user_id"):
        billed = f"{billed}  [Telegram ID: {invoice['user_id']}]".strip()
    pdf.multi_cell(0, 6, clean_pdf_text(billed) or "-")
    pdf.cell(45, 6, "Payment:")
    method = clean_pdf_text(invoice.get("payment_method") or "balance")
    status = clean_pdf_text((invoice.get("status") or "paid").upper())
    pdf.cell(0, 6, f"{method} - {status}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    # Items table: Item | Qty | Price | Amount  (190mm usable -> 100/15/35/40)
    pdf.set_fill_color(235, 235, 235)
    pdf.set_font("helvetica", "B", 11)
    for title, width in (("Item", 100), ("Qty", 15), ("Price", 35), ("Amount", 40)):
        pdf.cell(width, 8, title, border=1, fill=True,
                 align="R" if title != "Item" else "L")
    pdf.ln(8)

    pdf.set_font("helvetica", "", 11)
    for line in items:
        name = clean_pdf_text(line.get("name")) or "-"
        qty = int(line.get("quantity") or 1)
        price = Decimal(str(line.get("price", 0)))
        pdf.cell(100, 7, name, border=1)
        pdf.cell(15, 7, str(qty), border=1, align="R")
        pdf.cell(35, 7, format_money(price, currency), border=1, align="R")
        pdf.cell(40, 7, format_money(price * qty, currency), border=1, align="R")
        pdf.ln(7)
        # Delivered codes under the line, in mono font.
        values = [clean_pdf_text(v, collapse=False) for v in (line.get("values") or [])]
        values = [v for v in values if v]
        if values:
            pdf.set_font("courier", "", 9)
            for value in values:
                pdf.set_x(pdf.l_margin + 6)
                pdf.multi_cell(0, 5, f"Delivered: {value}")
            pdf.set_font("helvetica", "", 11)
            pdf.ln(1)

    # Total.
    pdf.ln(3)
    pdf.set_font("helvetica", "B", 13)
    pdf.cell(130, 9, "Total paid:")
    pdf.cell(60, 9, format_money(invoice.get("total", 0), currency), align="R",
             new_x="LMARGIN", new_y="NEXT")

    pdf.ln(10)
    pdf.set_draw_color(180, 180, 180)
    pdf.set_line_width(0.3)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
    pdf.ln(4)
    pdf.set_font("helvetica", "I", 10)
    pdf.multi_cell(0, 5, clean_pdf_text(
        f"Thank you for shopping at {shop}. This invoice is your proof of "
        "payment. Delivered codes listed above are unique to your order - "
        "please keep them safe and do not share them with anyone."
    ))

    return bytes(pdf.output())


async def send_invoice_document(
        bot, chat_id: int, invoice: dict,
        buyer_name: str = "", buyer_username: str = "") -> bool:
    """Build and send the PDF for an existing invoice snapshot. Never raises."""
    try:
        pdf_bytes = build_invoice_pdf(invoice, buyer_name, buyer_username)
        number = invoice_number(invoice.get("id") or 0)
        await bot.send_document(
            chat_id=chat_id,
            document=BufferedInputFile(pdf_bytes, filename=f"invoice-{number}.pdf"),
            caption=localize(
                "invoices.caption",
                number=number,
                total=format_money(invoice.get("total", 0), invoice.get("currency") or "INR"),
            ),
        )
        return True
    except Exception:
        logger.exception("Failed to send invoice %s to chat %s",
                         invoice.get("id"), chat_id)
        return False


async def record_and_send_invoice(
        bot, *, user_id: int, buyer_name: str = "", buyer_username: str = "",
        items: list[dict], total, currency: str = "INR",
        payment_method: str = "balance") -> int | None:
    """Store the invoice for a completed purchase and DM the PDF to the buyer.

    Returns the invoice id (or None on failure). Never raises — a purchase
    that already succeeded must not fail because its receipt did.
    """
    try:
        # Lazy import: bot.database -> ... -> bot.misc.services cycle guard
        # (same reason admin_notify imports the DB lazily).
        from bot.database.methods.invoice import create_invoice

        invoice = await create_invoice(
            user_id=user_id, items=items, total=total,
            currency=currency, payment_method=payment_method,
        )
        if not invoice:
            return None
        await send_invoice_document(
            bot, user_id, invoice,
            buyer_name=_as_text(buyer_name), buyer_username=_as_text(buyer_username),
        )
        return invoice["id"]
    except Exception:
        logger.exception("Failed to record/send invoice for user %s", user_id)
        return None
