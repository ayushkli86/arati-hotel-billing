# Copyright 2026 AI Memory System. All rights reserved.
"""Business date, invoice numbering, and money-safe billing operations."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from sqlalchemy import update
from sqlalchemy.orm import Session

from ..models import Invoice, Payment

BUSINESS_TZ = ZoneInfo("Asia/Kathmandu")


def local_now() -> datetime:
    return datetime.now(BUSINESS_TZ)


def money(value: float | Decimal | None) -> str:
    return f"NPR {float(value or 0):,.2f}"


def amount_in_words(value: float | Decimal | None) -> str:
    """Format an NPR amount using Nepal's lakh/crore numbering convention."""
    amount = Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    rupees = int(amount)
    paisa = int((amount - rupees) * 100)
    ones = ("Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
            "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
            "Seventeen", "Eighteen", "Nineteen")
    tens = ("", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety")

    def under_thousand(number: int) -> str:
        parts = []
        if number >= 100:
            parts.extend((ones[number // 100], "Hundred"))
            number %= 100
        if number >= 20:
            parts.append(tens[number // 10])
            number %= 10
        if number:
            parts.append(ones[number])
        return " ".join(parts)

    if rupees == 0:
        words = "Zero"
    else:
        chunks = ((10_000_000, "Crore"), (100_000, "Lakh"), (1_000, "Thousand"), (1, ""))
        parts = []
        for divisor, label in chunks:
            count, rupees = divmod(rupees, divisor)
            if count:
                parts.extend((under_thousand(count), label) if label else (under_thousand(count),))
        words = " ".join(parts)
    result = f"{words} Rupees"
    if paisa:
        result += f" and {under_thousand(paisa)} Paisa"
    return result + " Only"



def collect_payment(
    db: Session, invoice: Invoice, amount: Decimal | float | str, method: str,
    username: str, user_id: int | None = None, idempotency_key: str | None = None,
) -> None:
    try:
        value = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError("Enter a valid payment amount.") from exc
    if idempotency_key and db.query(Payment).filter(Payment.idempotency_key == idempotency_key).first():
        return
    outstanding = Decimal(str(invoice.balance or 0)).quantize(Decimal("0.01"))
    if not value.is_finite() or value <= 0 or value > outstanding:
        raise ValueError("Payment must be greater than zero and no more than the outstanding balance.")
    if invoice.status not in {"issued", "partial", "paid"} or outstanding <= 0:
        raise ValueError("This receipt is not eligible to receive another payment.")
    paid_before = Decimal(str(invoice.paid_amount or 0)).quantize(Decimal("0.01"))
    paid_after = (paid_before + value).quantize(Decimal("0.01"))
    balance_after = (outstanding - value).quantize(Decimal("0.01"))
    status_after = "paid" if balance_after == 0 else "partial"

    # A row lock is not effective on SQLite. Compare-and-set the exact values
    # read above so a concurrent void or payment cannot overwrite newer state.
    changed = db.execute(
        update(Invoice)
        .where(
            Invoice.id == invoice.id,
            Invoice.status.in_(("issued", "partial", "paid")),
            Invoice.status == invoice.status,
            Invoice.balance == outstanding,
            Invoice.paid_amount == paid_before,
        )
        .values(paid_amount=paid_after, balance=balance_after, status=status_after)
        .execution_options(synchronize_session=False)
    )
    if changed.rowcount != 1:
        raise ValueError("This receipt changed while the payment was being saved. Refresh and try again.")
    invoice.paid_amount = paid_after
    invoice.balance = balance_after
    invoice.status = status_after
    now = datetime.now(timezone.utc)
    db.add(Payment(
        invoice=invoice, amount=value, method=method, received_by=username,
        invoice_number=invoice.invoice_number,
        business_date=now.astimezone(BUSINESS_TZ).date().isoformat(),
        paid_at=now.replace(tzinfo=None), user_id=user_id,
        entry_type="payment", idempotency_key=idempotency_key,
    ))
    # Completed checkout releases a room once its invoice has been settled.
    if invoice.balance == 0 and invoice.stay is not None and invoice.stay.status == "checked_out":
        invoice.stay.room.status = "dirty"
        invoice.stay.room.housekeeping_status = "dirty"
