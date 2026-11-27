"""Income reporting from the posted payment ledger.

Invoice lines remain useful for detail and classification, but only posted
payments and explicit reversals affect recognised income.  Draft and unpaid
receipts therefore cannot inflate Dashboard, Day Book, or Income reports.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .models import CatalogItem, Invoice, InvoiceItem, Payment, Refund

INCOME_CATEGORIES = ("Room Revenue", "Fooding", "Drinks", "Final / Grand Total")
PAYMENT_METHODS = ("Cash", "Card", "Bank Transfer", "Digital Wallet", "Other")
ISSUED_STATUSES = ("issued", "paid", "partial")
CENT = Decimal("0.01")
ZERO = Decimal("0.00")

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DEMO_ROOM_NUMBER = re.compile(r"^[A-Za-z][0-9a-fA-F]{6}$")
_DEMO_ROOM_TYPE = re.compile(r"\b(test|updated)\b", re.IGNORECASE)
_DEMO_GUEST_NAME = re.compile(
    r"(\btest\b|analytics|print test|draft lifecycle|booked guest|cancellation guest|"
    r"ledger guest|draft owner|new unique guest|protected guest|updated guest|"
    r"other guest|reserved guest|payment methods|receipt guest|room ops|void me|"
    r"next guest)",
    re.IGNORECASE,
)
_DEMO_HEX_SUFFIX = re.compile(r"\s[0-9a-f]{4,6}$", re.IGNORECASE)
_DEMO_INVOICE_PREFIX = re.compile(
    r"^(TEST|RCPT|LEDGE|REPOR|ANALY|OTHER|METHO|GUEST|DRAFT)", re.IGNORECASE
)
_DRINK_WORDS = re.compile(
    r"\b(drink|drinks|beverage|beverages|bar|juice|coffee|tea|cold beverage|"
    r"soft drink|soft drinks|beer|soda|lemonade)\b",
    re.IGNORECASE,
)
_ROOM_WORDS = re.compile(r"\b(room|rooms|lodging|accommodation)\b", re.IGNORECASE)


def dec(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value if value is not None else 0))
    except Exception:
        return ZERO


def cents(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def num(value: object) -> float:
    return float(cents(dec(value)))


def parse_day(value: str | None, default: str | None = None) -> str:
    raw = (value or "").strip()
    if not raw and default:
        raw = default
    if not _DAY_RE.match(raw):
        raise ValueError("Date must use YYYY-MM-DD format.")
    date.fromisoformat(raw)
    return raw


def parse_month(value: str | None, default: str | None = None) -> str:
    raw = (value or "").strip()
    if not raw and default:
        raw = default
    if not re.match(r"^\d{4}-\d{2}$", raw):
        raise ValueError("Month must use YYYY-MM format.")
    date.fromisoformat(raw + "-01")
    return raw


def month_bounds(month: str) -> tuple[str, str]:
    first = date.fromisoformat(month + "-01")
    if first.month == 12:
        last = first.replace(year=first.year + 1, month=1, day=1) - timedelta(days=1)
    else:
        last = first.replace(month=first.month + 1, day=1) - timedelta(days=1)
    return first.isoformat(), last.isoformat()


def is_demo_invoice(invoice: Invoice) -> bool:
    number = (invoice.invoice_number or "").strip()
    if _DEMO_INVOICE_PREFIX.match(number):
        return True
    guest = (invoice.guest_name or "").strip()
    room = (invoice.room_number or "").strip()
    if _DEMO_GUEST_NAME.search(guest) or _DEMO_HEX_SUFFIX.search(guest):
        return True
    if _DEMO_ROOM_NUMBER.match(room):
        return True
    if invoice.room is not None:
        if _DEMO_ROOM_NUMBER.match((invoice.room.number or "").strip()):
            return True
        if _DEMO_ROOM_TYPE.search((invoice.room.type or "").strip()):
            return True
    return False


def classify(item: InvoiceItem) -> str:
    catalog: CatalogItem | None = item.catalog_item
    category = (item.category or "").strip().lower()
    menu_group = (catalog.menu_group if catalog else "") or ""
    catalog_category = (catalog.category if catalog else "") or ""
    description = (item.description or "") or ""
    if category == "room" or _ROOM_WORDS.search(catalog_category):
        return "Room Revenue"
    joined = " ".join((menu_group, catalog_category, category, description))
    if _DRINK_WORDS.search(joined):
        return "Drinks"
    return "Fooding"


def _issued_invoices(db: Session, start: str, end: str) -> list[Invoice]:
    query = select(Invoice).where(
        Invoice.status.in_(ISSUED_STATUSES),
        Invoice.bill_date.between(start, end),
        Invoice.is_draft.is_(False),
        Invoice.invoice_number.notlike("DRAFT-%"),
    )
    return list(db.scalars(query.order_by(Invoice.bill_date, Invoice.id)))


def _details_row(**kwargs) -> dict:
    row = {key: (num(value) if isinstance(value, Decimal) else value) for key, value in kwargs.items()}
    row.setdefault("note", "")
    row.setdefault("payment_method", "")
    return row


def build_income(db: Session, start: str, end: str) -> dict:
    totals = {
        "gross_income": ZERO,
        "discounts": ZERO,
        "refunds": ZERO,
        "net_income": ZERO,
        "collected": ZERO,
        "grand_total": ZERO,
        "outstanding": ZERO,
    }
    by_category = {name: ZERO for name in INCOME_CATEGORIES}
    by_date: dict[str, dict] = defaultdict(
        lambda: {
            "gross_income": ZERO,
            "discounts": ZERO,
            "refunds": ZERO,
            "net_income": ZERO,
            "collected": ZERO,
            "grand_total": ZERO,
            "invoice_count": 0,
        }
    )
    by_method: dict[str, Decimal] = defaultdict(lambda: ZERO)
    details: list[dict] = []
    invoice_count = 0

    for invoice in _issued_invoices(db, start, end):
        if is_demo_invoice(invoice):
            continue
        invoice_count += 1
        business_date = invoice.bill_date or invoice.issue_date.date().isoformat()
        by_date[business_date]["invoice_count"] += 1
        items = [line for line in invoice.items if dec(line.quantity) * dec(line.rate) > ZERO]
        gross = sum((dec(line.quantity) * dec(line.rate) for line in items), ZERO)
        line_discount = sum((dec(line.discount_amount) for line in items), ZERO)
        invoice_discount = max(ZERO, dec(invoice.discount_amount))
        item_discount = max(ZERO, dec(invoice.item_discount))
        line_net_total = max(ZERO, gross - line_discount)
        invoice_net = max(ZERO, dec(invoice.net_subtotal))
        denominator = invoice_net if invoice_net > ZERO else line_net_total
        grand_total = max(ZERO, dec(invoice.total))

        for line in items:
            line_gross = dec(line.quantity) * dec(line.rate)
            own_discount = min(dec(line.discount_amount), line_gross)
            line_net = max(ZERO, line_gross - own_discount)
            share = (line_net / denominator) if denominator > ZERO else ZERO
            inv_share = cents(invoice_discount * share)
            item_share = cents(item_discount * share)
            net = max(ZERO, line_gross - own_discount - inv_share - item_share)
            category = classify(line)
            by_category[category] += net
            by_category["Final / Grand Total"] += cents(grand_total * share)
            by_date[business_date]["gross_income"] += line_gross
            by_date[business_date]["discounts"] += own_discount
            by_date[business_date]["net_income"] += net
            by_date[business_date]["grand_total"] += cents(grand_total * share)
            details.append(_details_row(
                kind="Sale",
                business_date=business_date,
                reference=invoice.invoice_number,
                guest=invoice.guest_name or "Walk-in guest",
                category=category,
                description=line.description,
                quantity=dec(line.quantity),
                rate=dec(line.rate),
                gross=line_gross,
                discount=cents(own_discount + inv_share + item_share),
                net=net,
                amount=cents(grand_total * share),
                payment_method=invoice.payment_method or "",
                note="Invoice line",
            ))
        totals["gross_income"] += gross
        totals["discounts"] += line_discount + invoice_discount + item_discount
        totals["net_income"] += max(ZERO, gross - line_discount - invoice_discount - item_discount)
        totals["grand_total"] += grand_total
        totals["outstanding"] += max(ZERO, dec(invoice.balance))

    # Reporting is a view of the posted money ledger.  Invoice lines are kept
    # above for category/detail presentation, but must never determine income:
    # an issued or unpaid receipt is not revenue and a reversal is negative.
    totals["gross_income"] = ZERO
    totals["net_income"] = ZERO
    totals["grand_total"] = ZERO
    totals["collected"] = ZERO
    by_category = {name: ZERO for name in INCOME_CATEGORIES}
    for values in by_date.values():
        values["gross_income"] = ZERO
        values["net_income"] = ZERO
        values["grand_total"] = ZERO
        values["collected"] = ZERO

    payments = list(db.scalars(
        select(Payment).options(selectinload(Payment.invoice)).where(
            Payment.business_date.between(start, end),
            Payment.entry_type.in_(("payment", "reversal")),
        ).order_by(Payment.business_date, Payment.id)
    ))
    for payment in payments:
        if payment.invoice is not None and payment.invoice.is_draft:
            continue
        amount = cents(dec(payment.amount))
        method = payment.method or "Cash"
        by_method[method] += amount
        totals["collected"] += amount
        if amount > ZERO:
            totals["gross_income"] += amount
        totals["net_income"] += amount
        totals["grand_total"] += amount
        key = payment.business_date or start
        by_date[key]["gross_income"] += max(ZERO, amount)
        by_date[key]["net_income"] += amount
        by_date[key]["collected"] += amount
        by_date[key]["grand_total"] += amount
        details.append(_details_row(
            kind="Payment",
            business_date=key,
            reference=payment.invoice_number or "",
            guest="",
            category="Collection",
            description=payment.note or "Payment received",
            quantity=Decimal("0"),
            rate=Decimal("0"),
            gross=Decimal("0"),
            discount=Decimal("0"),
            net=Decimal("0"),
            amount=amount,
            payment_method=method,
            note="Payment ledger",
        ))

    refunds = list(db.scalars(
        select(Refund).where(
            Refund.business_date.between(start, end),
            Refund.kind == "refund",
        ).order_by(Refund.business_date, Refund.id)
    ))
    for refund in refunds:
        amount = max(ZERO, dec(refund.amount))
        key = refund.business_date or start
        totals["refunds"] += amount
        by_date[key]["refunds"] += amount
        by_date[key]["net_income"] -= amount
        totals["net_income"] -= amount
        details.append(_details_row(
            kind="Refund",
            business_date=key,
            reference=refund.invoice_number or "",
            guest="",
            category="Refund",
            description=refund.reason or "Refund issued",
            quantity=Decimal("0"),
            rate=Decimal("0"),
            gross=Decimal("0"),
            discount=Decimal("0"),
            net=-amount,
            amount=-amount,
            payment_method=refund.method or "",
            note="Refund ledger",
        ))

    return {
        **{key: num(value) for key, value in totals.items()},
        "invoice_count": invoice_count,
        "by_category": {key: num(value) for key, value in by_category.items()},
        "by_method": {key: num(value) for key, value in by_method.items()},
        "by_date": {
            key: {name: num(value) for name, value in values.items()}
            for key, values in sorted(by_date.items())
        },
        "details": details,
    }


def empty_income() -> dict:
    return {
        "gross_income": 0.0,
        "discounts": 0.0,
        "refunds": 0.0,
        "net_income": 0.0,
        "collected": 0.0,
        "grand_total": 0.0,
        "outstanding": 0.0,
        "invoice_count": 0,
        "by_category": {name: 0.0 for name in INCOME_CATEGORIES},
        "by_method": {},
        "by_date": {},
        "details": [],
    }


def snapshot_json(report: dict) -> str:
    return json.dumps(report, sort_keys=True)
