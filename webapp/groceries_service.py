from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .income_service import cents, dec, num, parse_day
from .models import (
    AccountingDay,
    BankActivity,
    GroceryEntry,
    HotelSetting,
    SalaryEntry,
    User,
)
from .services import local_now


ZERO = Decimal("0.00")


def _now():
    return local_now().replace(tzinfo=None)


def _ensure_open(db: Session, business_date: str, *, allow_closed: bool) -> None:
    day = db.get(AccountingDay, business_date)
    if day and day.status == "closed" and not allow_closed:
        raise ValueError(f"{business_date} is closed. Ask an administrator to reopen it.")


def _row_dict(row: Any, *, bank: bool = False) -> dict:
    values = {
        "id": row.id,
        "business_date": row.business_date,
        "description": row.description,
        "remarks": row.remarks,
    }
    if bank:
        values.update({
            "debit": num(row.debit),
            "credit": num(row.credit),
            "balance": num(row.balance),
        })
    else:
        values["amount"] = num(row.amount)
    return values


def _opening_balance(db: Session, business_date: str) -> Decimal:
    setting = db.get(HotelSetting, "bank_opening_balance")
    opening = cents(dec(setting.value if setting and setting.value is not None else "0"))
    prior = db.scalar(
        select(BankActivity.balance)
        .where(BankActivity.business_date < business_date)
        .order_by(BankActivity.business_date.desc(), BankActivity.id.desc())
        .limit(1)
    )
    if prior is not None:
        opening = cents(dec(prior))
    return opening


def recompute_balances_from(db: Session, business_date: str) -> None:
    dates = db.scalars(
        select(BankActivity.business_date)
        .where(BankActivity.business_date >= business_date)
        .distinct()
        .order_by(BankActivity.business_date)
    ).all()
    for current_date in dates:
        balance = _opening_balance(db, current_date)
        rows = db.scalars(
            select(BankActivity)
            .where(BankActivity.business_date == current_date)
            .order_by(BankActivity.id)
        ).all()
        for row in rows:
            balance = cents(balance + cents(row.credit) - cents(row.debit))
            row.balance = balance


def list_groceries(db: Session, business_date: str) -> tuple[list[dict], float]:
    rows = db.scalars(
        select(GroceryEntry)
        .where(GroceryEntry.business_date == business_date)
        .order_by(GroceryEntry.id)
    ).all()
    total = sum((cents(row.amount) for row in rows), ZERO)
    return [_row_dict(row) for row in rows], num(total)


def list_salaries(db: Session, business_date: str) -> tuple[list[dict], float]:
    rows = db.scalars(
        select(SalaryEntry)
        .where(SalaryEntry.business_date == business_date)
        .order_by(SalaryEntry.id)
    ).all()
    total = sum((cents(row.amount) for row in rows), ZERO)
    return [_row_dict(row) for row in rows], num(total)


def list_bank(db: Session, business_date: str) -> tuple[list[dict], float, float]:
    opening = _opening_balance(db, business_date)
    balance = opening
    result: list[dict] = []
    rows = db.scalars(
        select(BankActivity)
        .where(BankActivity.business_date == business_date)
        .order_by(BankActivity.id)
    ).all()
    for row in rows:
        balance = cents(balance + cents(row.credit) - cents(row.debit))
        result.append(_row_dict(row, bank=True))
    return result, num(opening), num(balance)


def save_simple_rows(
    db: Session,
    model: type[GroceryEntry] | type[SalaryEntry],
    payload: list[dict],
    user: User,
    *,
    allow_closed: bool,
    fallback_description: str,
) -> list[dict]:
    changes: list[dict] = []
    for item in payload:
        business_date = parse_day(str(item.get("business_date") or ""))
        _ensure_open(db, business_date, allow_closed=allow_closed)
        amount = cents(dec(item.get("amount")))
        if amount <= ZERO:
            raise ValueError("Amount must be greater than zero.")
        values = {
            "business_date": business_date,
            "description": str(item.get("description") or "").strip()[:240] or fallback_description,
            "amount": amount,
            "remarks": str(item.get("remarks") or "")[:2000],
        }
        row_id = int(item.get("id") or 0)
        if row_id:
            row = db.get(model, row_id)
            if row is None:
                raise ValueError(f"Row #{row_id} no longer exists.")
            _ensure_open(db, row.business_date, allow_closed=allow_closed)
            before = {
                "business_date": row.business_date,
                "description": row.description,
                "amount": num(row.amount),
            }
            for key, value in values.items():
                setattr(row, key, value)
            row.updated_by = user.id
            row.updated_at = _now()
            changes.append({"action": "update", "id": row.id, "before": before, "after": {
                "business_date": business_date,
                "description": values["description"],
                "amount": num(amount),
            }})
        else:
            row = model(
                **values,
                created_by=user.id,
                created_by_name=user.username,
            )
            db.add(row)
            db.flush()
            changes.append({"action": "create", "id": row.id, "before": {}, "after": {
                "business_date": business_date,
                "description": values["description"],
                "amount": num(amount),
            }})
    return changes


def save_bank_rows(
    db: Session, payload: list[dict], user: User, *, allow_closed: bool
) -> list[dict]:
    changes: list[dict] = []
    touched: set[str] = set()
    for item in payload:
        business_date = parse_day(str(item.get("business_date") or ""))
        _ensure_open(db, business_date, allow_closed=allow_closed)
        raw_debit = dec(item.get("debit"))
        raw_credit = dec(item.get("credit"))
        if not raw_debit.is_finite() or not raw_credit.is_finite():
            raise ValueError("Debit and credit must be finite valid amounts.")
        debit = cents(raw_debit)
        credit = cents(raw_credit)
        if debit < ZERO or credit < ZERO:
            raise ValueError("Debit and credit cannot be negative.")
        if debit > ZERO and credit > ZERO:
            raise ValueError("Enter either a debit or a credit, not both.")
        if debit == ZERO and credit == ZERO:
            raise ValueError("Enter a debit or credit amount.")
        values = {
            "business_date": business_date,
            "description": str(item.get("description") or "").strip()[:240] or "Bank transaction",
            "debit": debit,
            "credit": credit,
            "remarks": str(item.get("remarks") or "")[:2000],
        }
        row_id = int(item.get("id") or 0)
        if row_id:
            row = db.get(BankActivity, row_id)
            if row is None:
                raise ValueError(f"Bank row #{row_id} no longer exists.")
            _ensure_open(db, row.business_date, allow_closed=allow_closed)
            before = {
                "business_date": row.business_date,
                "description": row.description,
                "debit": num(row.debit),
                "credit": num(row.credit),
            }
            touched.add(row.business_date)
            for key, value in values.items():
                setattr(row, key, value)
            row.updated_by = user.id
            row.updated_at = _now()
            changes.append({"action": "update", "id": row.id, "before": before, "after": {
                "business_date": business_date,
                "description": values["description"],
                "debit": num(debit),
                "credit": num(credit),
            }})
        else:
            row = BankActivity(
                **values,
                created_by=user.id,
                created_by_name=user.username,
            )
            db.add(row)
            db.flush()
            changes.append({"action": "create", "id": row.id, "before": {}, "after": {
                "business_date": business_date,
                "description": values["description"],
                "debit": num(debit),
                "credit": num(credit),
            }})
        touched.add(business_date)

    if touched:
        recompute_balances_from(db, min(touched))
        for change in changes:
            row = db.get(BankActivity, change["id"])
            if row:
                change["after"]["balance"] = num(row.balance)
    return changes


def delete_simple_row(
    db: Session,
    model: type[GroceryEntry] | type[SalaryEntry],
    row_id: int,
    user: User,
    *,
    allow_closed: bool,
) -> dict:
    row = db.get(model, row_id)
    if row is None:
        raise ValueError("Row not found.")
    _ensure_open(db, row.business_date, allow_closed=allow_closed)
    before = _row_dict(row)
    db.delete(row)
    return {"action": "delete", "id": row_id, "before": before, "after": {}}


def delete_bank_row(
    db: Session, row_id: int, user: User, *, allow_closed: bool
) -> dict:
    row = db.get(BankActivity, row_id)
    if row is None:
        raise ValueError("Bank row not found.")
    business_date = row.business_date
    _ensure_open(db, business_date, allow_closed=allow_closed)
    before = _row_dict(row, bank=True)
    db.delete(row)
    db.flush()
    recompute_balances_from(db, business_date)
    return {"action": "delete", "id": row_id, "before": before, "after": {}}
