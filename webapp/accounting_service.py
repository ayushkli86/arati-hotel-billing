"""Manual expense ledger, daily accounting close/reopen, and Excel import helpers."""

from __future__ import annotations

import csv
import io
from collections import defaultdict
import json
import logging
import re
import threading
from datetime import date, datetime, timedelta
from decimal import InvalidOperation
from typing import Any, Callable, Sequence

from openpyxl import load_workbook
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .database import SessionLocal
from .groceries_service import list_bank, list_groceries, list_salaries
from .income_service import (
    ZERO,
    build_income,
    cents,
    dec,
    month_bounds,
    num,
    parse_day,
)
from .models import (
    AccountingDay,
    AccountingSnapshot,
    AuditLog,
    BankActivity,
    Expense,
    ExpenseCategory,
    ExpenseImportBatch,
    GroceryEntry,
    HotelSetting,
    Invoice,
    ManualIncome,
    Payment,
    Refund,
    SalaryEntry,
    SchedulerRun,
    User,
)
from .services.legacy import local_now

_log = logging.getLogger("webapp.accounting")
DEFAULT_EXPENSE_CATEGORIES = ("Grocery", "Salary", "Bank Interest", "Egg", "Oil", "Vet")
IMPORT_HEADERS = (
    "Date", "Category", "Description", "Amount (NPR)",
    "Payment Method", "Vendor", "Remarks", "Reference",
)
MAX_IMPORT_ROWS = 500
_DAY_YMD = re.compile(r"^\d{4}[/-]\d{2}[/-]\d{2}$")
_DAY_DMY = re.compile(r"^\d{2}[/-]\d{2}[/-]\d{4}$")


def seed_expense_categories(db: Session, username: str = "system") -> int:
    added = 0
    for index, name in enumerate(DEFAULT_EXPENSE_CATEGORIES):
        if not db.scalar(select(ExpenseCategory).where(ExpenseCategory.name == name)):
            db.add(ExpenseCategory(
                name=name, sort_order=index * 10, active=True, created_by=username
            ))
            added += 1
    if added:
        db.commit()
    return added


def category_map(db: Session, active_only: bool = False) -> list[dict]:
    query = select(ExpenseCategory).order_by(ExpenseCategory.sort_order, ExpenseCategory.id)
    if active_only:
        query = query.where(ExpenseCategory.active.is_(True))
    return [
        {"id": row.id, "name": row.name, "active": row.active}
        for row in db.scalars(query)
    ]


def get_or_create_category(db: Session, name: str, username: str) -> ExpenseCategory | None:
    clean = (name or "").strip()
    if not clean:
        return None
    row = db.scalar(select(ExpenseCategory).where(func.lower(ExpenseCategory.name) == clean.lower()))
    if row:
        return row
    row = ExpenseCategory(
        name=clean[:100], sort_order=900, active=True, created_by=username
    )
    db.add(row)
    db.flush()
    return row


def expense_rows(db: Session, start: str, end: str) -> tuple[list[dict], dict[str, float]]:
    rows = list(db.scalars(
        select(Expense)
        .join(ExpenseCategory, Expense.category_id == ExpenseCategory.id)
        .where(Expense.business_date.between(start, end))
        .order_by(Expense.business_date, Expense.id)
    ))
    by_category = {name: 0.0 for name in DEFAULT_EXPENSE_CATEGORIES}
    payload: list[dict] = []
    for row in rows:
        category = row.category.name if row.category else "Uncategorised"
        amount = num(row.amount)
        by_category[category] = round(by_category.get(category, 0.0) + amount, 2)
        payload.append({
            "id": row.id,
            "business_date": row.business_date,
            "category_id": row.category_id,
            "category": category,
            "description": row.description or "",
            "amount": amount,
            "payment_method": row.payment_method or "Cash",
            "vendor": row.vendor or "",
            "remarks": row.remarks or "",
            "reference_no": row.reference_no or "",
            "source": row.source or "manual",
            "created_by_name": row.created_by_name or "",
            "created_at": row.created_at.isoformat(sep=" ") if row.created_at else "",
            "updated_at": row.updated_at.isoformat(sep=" ") if row.updated_at else "",
        })
    return payload, by_category


def manual_income_rows(db: Session, start: str, end: str) -> tuple[list[dict], float]:
    rows = list(db.scalars(
        select(ManualIncome)
        .where(ManualIncome.business_date.between(start, end))
        .order_by(ManualIncome.business_date, ManualIncome.id)
    ))
    payload: list[dict] = []
    total = 0.0
    for row in rows:
        amount = num(row.amount)
        total = round(total + amount, 2)
        payload.append({
            "id": row.id,
            "business_date": row.business_date,
            "description": row.description or "",
            "amount": amount,
            "remarks": row.remarks or "",
            "source": row.source or "manual",
            "created_by_name": row.created_by_name or "",
            "created_at": row.created_at.isoformat(sep=" ") if row.created_at else "",
            "updated_at": row.updated_at.isoformat(sep=" ") if row.updated_at else "",
        })
    return payload, total


def grocery_sheet_totals_by_date(db: Session, start: str, end: str) -> dict[str, dict[str, float]]:
    by_date: dict[str, dict[str, float]] = defaultdict(lambda: {"grocery": 0.0, "salary": 0.0})
    for row in db.scalars(
        select(GroceryEntry).where(GroceryEntry.business_date.between(start, end))
    ):
        bucket = by_date[row.business_date]
        bucket["grocery"] = round(bucket["grocery"] + num(row.amount), 2)
    for row in db.scalars(
        select(SalaryEntry).where(SalaryEntry.business_date.between(start, end))
    ):
        bucket = by_date[row.business_date]
        bucket["salary"] = round(bucket["salary"] + num(row.amount), 2)
    return dict(by_date)


def snapshot_details(report: dict) -> dict:
    summary = report["summary"]
    return {
        "income": report["income"]["details"],
        "expenses": report["expenses"],
        "by_category": report["income"]["by_category"],
        "expense_categories": report["expense_categories"],
        "sheet_totals": {
            "grocery": summary.get("grocery_total", 0.0),
            "salary": summary.get("salary_total", 0.0),
            "bank_opening": summary.get("bank_opening", 0.0),
            "bank_closing": summary.get("bank_closing", 0.0),
            "grocery_rows": report.get("grocery_rows", []),
            "salary_rows": report.get("salary_rows", []),
            "bank_rows": report.get("bank_rows", []),
        },
    }


def build_daily_report(db: Session, business_date: str) -> dict:
    income = build_income(db, business_date, business_date)
    manual_income, manual_income_total = manual_income_rows(db, business_date, business_date)
    expenses, by_category = expense_rows(db, business_date, business_date)
    grocery_rows, grocery_total = list_groceries(db, business_date)
    salary_rows, salary_total = list_salaries(db, business_date)
    bank_rows, bank_opening, bank_closing = list_bank(db, business_date)
    sheet_expense_total = round(grocery_total + salary_total, 2)
    expense_total = round(sum((row["amount"] for row in expenses), 0.0) + sheet_expense_total, 2)
    net_income = round(income["net_income"] + manual_income_total, 2)
    day = db.get(AccountingDay, business_date)
    summary = {
        "business_date": business_date,
        "gross_income": round(income["gross_income"] + manual_income_total, 2),
        "discounts": income["discounts"],
        "refunds": income["refunds"],
        "net_income": net_income,
        "collected": income["collected"],
        "expenses": expense_total,
        "profit_loss": round(net_income - expense_total, 2),
        "grand_total": round(income["grand_total"] + manual_income_total, 2),
        "outstanding": income["outstanding"],
        "invoice_count": income["invoice_count"],
        "grocery_total": grocery_total,
        "salary_total": salary_total,
        "bank_opening": bank_opening,
        "bank_closing": bank_closing,
        "status": day.status if day else "open",
        "version": day.version if day else 0,
    }
    return {
        "summary": summary,
        "income": income,
        "manual_income": manual_income,
        "expenses": expenses,
        "expense_categories": by_category,
        "grocery_rows": grocery_rows,
        "salary_rows": salary_rows,
        "bank_rows": bank_rows,
        "day": day,
    }


def monthly_summary(db: Session, month: str) -> dict:
    start, end = month_bounds(month)
    income = build_income(db, start, end)
    manual_income, manual_income_total = manual_income_rows(db, start, end)
    expenses, by_category = expense_rows(db, start, end)
    sheet_by_date = grocery_sheet_totals_by_date(db, start, end)
    expense_by_date: dict[str, float] = defaultdict(float)
    manual_income_by_date: dict[str, float] = defaultdict(float)
    for row in expenses:
        expense_by_date[row["business_date"]] += row["amount"]
    for row in manual_income:
        manual_income_by_date[row["business_date"]] += row["amount"]
    days: dict[str, dict] = {}
    cursor = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while cursor <= last:
        key = cursor.isoformat()
        source = income["by_date"].get(key, {})
        sheet = sheet_by_date.get(key, {})
        sheet_total = round(sheet.get("grocery", 0.0) + sheet.get("salary", 0.0), 2)
        expense_total = round(expense_by_date.get(key, 0.0) + sheet_total, 2)
        manual_total = round(manual_income_by_date.get(key, 0.0), 2)
        net_income = round(source.get("net_income", 0.0) + manual_total, 2)
        days[key] = {
            "gross_income": round(source.get("gross_income", 0.0) + manual_total, 2),
            "discounts": source.get("discounts", 0.0),
            "refunds": source.get("refunds", 0.0),
            "net_income": net_income,
            "collected": source.get("collected", 0.0),
            "expenses": expense_total,
            "profit_loss": round(net_income - expense_total, 2),
            "invoice_count": source.get("invoice_count", 0),
        }
        cursor += timedelta(days=1)
    sheet_expense_sum = round(sum(
        values["grocery"] + values["salary"] for values in sheet_by_date.values()
    ), 2)
    expense_sum = round(sum(expense_by_date.values(), 0.0) + sheet_expense_sum, 2)
    net_total = round(income["net_income"] + manual_income_total, 2)
    totals = {
        "gross_income": round(income["gross_income"] + manual_income_total, 2),
        "discounts": income["discounts"],
        "refunds": income["refunds"],
        "net_income": net_total,
        "collected": income["collected"],
        "expenses": expense_sum,
        "profit_loss": round(net_total - expense_sum, 2),
        "invoice_count": income["invoice_count"],
    }
    return {
        "month": month,
        "start": start,
        "end": end,
        "days": days,
        "totals": totals,
        "income_categories": income["by_category"],
        "expense_categories": by_category,
    }


def ensure_day(db: Session, business_date: str) -> AccountingDay:
    day = db.get(AccountingDay, business_date)
    if day is None:
        day = AccountingDay(business_date=business_date, status="open", version=0)
        db.add(day)
        db.flush()
    return day


def _now() -> datetime:
    return local_now().replace(tzinfo=None)


def close_day(db: Session, business_date: str, username: str, *, force: bool = False) -> bool:
    day = ensure_day(db, business_date)
    if day.status == "closed" and not force:
        return False
    report = build_daily_report(db, business_date)
    previous = db.scalar(
        select(AccountingSnapshot)
        .where(
            AccountingSnapshot.business_date == business_date,
            AccountingSnapshot.kind == "close",
            AccountingSnapshot.superseded_by.is_(None),
        )
        .order_by(AccountingSnapshot.version.desc())
    )
    snapshot = AccountingSnapshot(
        business_date=business_date,
        version=day.version + 1,
        kind="close",
        totals_json=json.dumps(report["summary"], sort_keys=True),
        details_json=json.dumps(snapshot_details(report), sort_keys=True),
        created_by=username,
    )
    db.add(snapshot)
    db.flush()
    if previous:
        previous.superseded_by = snapshot.id
    day.status = "closed"
    day.version += 1
    day.closed_at = _now()
    day.closed_by = username
    day.reopened_at = None
    day.reopened_by = ""
    day.reopen_reason = ""
    day.updated_at = _now()
    db.commit()
    return True


def reopen_day(db: Session, business_date: str, username: str, reason: str) -> bool:
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A reason is required to reopen a closed day.")
    day = ensure_day(db, business_date)
    report = build_daily_report(db, business_date)
    snapshot = AccountingSnapshot(
        business_date=business_date,
        version=day.version + 1,
        kind="reopen",
        totals_json=json.dumps(report["summary"], sort_keys=True),
        details_json=json.dumps({**snapshot_details(report), "reason": reason}, sort_keys=True),
        created_by=username,
    )
    db.add(snapshot)
    db.flush()
    day.status = "reopened"
    day.version += 1
    day.reopened_at = _now()
    day.reopened_by = username
    day.reopen_reason = reason[:500]
    day.updated_at = _now()
    db.commit()
    return True


def snapshot_correction(db: Session, business_date: str, username: str) -> None:
    day = ensure_day(db, business_date)
    previous = db.scalar(
        select(AccountingSnapshot)
        .where(
            AccountingSnapshot.business_date == business_date,
            AccountingSnapshot.superseded_by.is_(None),
        )
        .order_by(AccountingSnapshot.version.desc())
    )
    report = build_daily_report(db, business_date)
    snapshot = AccountingSnapshot(
        business_date=business_date,
        version=day.version + 1,
        kind="correction",
        totals_json=json.dumps(report["summary"], sort_keys=True),
        details_json=json.dumps(snapshot_details(report), sort_keys=True),
        created_by=username,
    )
    db.add(snapshot)
    db.flush()
    if previous:
        previous.superseded_by = snapshot.id
    day.version += 1
    day.updated_at = _now()
    db.commit()


def has_activity(db: Session, business_date: str) -> bool:
    checks = (
        select(Invoice.id).where(Invoice.bill_date == business_date).limit(1),
        select(Payment.id).where(Payment.business_date == business_date).limit(1),
        select(Refund.id).where(Refund.business_date == business_date).limit(1),
        select(Expense.id).where(Expense.business_date == business_date).limit(1),
        select(ManualIncome.id).where(ManualIncome.business_date == business_date).limit(1),
        select(GroceryEntry.id).where(GroceryEntry.business_date == business_date).limit(1),
        select(SalaryEntry.id).where(SalaryEntry.business_date == business_date).limit(1),
        select(BankActivity.id).where(BankActivity.business_date == business_date).limit(1),
    )
    return any(db.scalar(check) is not None for check in checks)


def recover_missing_days(db: Session, lookback_days: int = 14) -> list[str]:
    today = local_now().date()
    closed: list[str] = []
    for offset in range(int(lookback_days), 0, -1):
        candidate = (today - timedelta(days=offset)).isoformat()
        day = db.get(AccountingDay, candidate)
        if day and day.status == "closed":
            continue
        if has_activity(db, candidate):
            if close_day(db, candidate, "scheduler:recovery"):
                closed.append(candidate)
    return closed


def _setting(db: Session, key: str, default: str = "") -> str:
    row = db.get(HotelSetting, key)
    return row.value if row and row.value is not None else default


def audit(db: Session, user: User | None, action: str, entity: str, entity_id: str, detail: str) -> None:
    db.add(AuditLog(
        user_id=user.id if user else None,
        username=user.username if user else "system",
        action=action,
        entity=entity,
        entity_id=str(entity_id),
        detail=detail[:2000],
    ))


class AccountingCloseScheduler:
    def __init__(self, stay_extension_callback: Callable[[Session], int] | None = None) -> None:
        self.stay_extension_callback = stay_extension_callback
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="accounting-close-scheduler", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        last_minute = ""
        while not self._stop.wait(20):
            minute = datetime.now().strftime("%Y-%m-%dT%H:%M")
            if minute != last_minute:
                last_minute = minute
                try:
                    self.run_once()
                except Exception:
                    _log.exception("Accounting close scheduler failed")

    def run_once(self) -> dict:
        with SessionLocal() as db:
            auto_extended = 0
            if self.stay_extension_callback is not None:
                try:
                    auto_extended = int(self.stay_extension_callback(db) or 0)
                except Exception:
                    db.rollback()
                    _log.exception("Automatic stay extension failed")
            if _setting(db, "accounting_auto_close_enabled", "1") != "1":
                return {"enabled": False, "auto_extended": auto_extended}
            close_time = _setting(db, "accounting_close_time", "00:01") or "00:01"
            now = local_now()
            if now.strftime("%H:%M") < close_time:
                return {"enabled": True, "due": False, "auto_extended": auto_extended}
            yesterday = (now.date() - timedelta(days=1)).isoformat()
            run = SchedulerRun(
                job_name="daily_accounting_close", business_date=yesterday,
                started_at=_now(), status="running"
            )
            db.add(run)
            db.flush()
            closed: list[str] = []
            try:
                if has_activity(db, yesterday) or db.get(AccountingDay, yesterday) is None:
                    if close_day(db, yesterday, "scheduler"):
                        closed.append(yesterday)
                lookback = int(_setting(db, "accounting_catchup_days", "14") or 14)
                closed.extend(
                    day for day in recover_missing_days(db, lookback) if day not in closed
                )
                run.status = "success"
                run.message = f"Closed: {', '.join(closed) if closed else 'nothing new'}"
            except Exception as exc:
                run.status = "failed"
                run.message = str(exc)[:1000]
                _log.exception("Accounting close run failed for %s", yesterday)
            run.finished_at = _now()
            db.commit()
            return {"enabled": True, "due": True, "closed": closed,
                    "auto_extended": auto_extended}


def _parse_import_date(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Date is required")
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if _DAY_YMD.match(raw):
        return parse_day(raw.replace("/", "-"))
    if _DAY_DMY.match(raw):
        parts = re.split(r"[/-]", raw)
        return parse_day(f"{parts[2]}-{parts[1]}-{parts[0]}")
    raise ValueError("Date must be YYYY-MM-DD or DD/MM/YYYY")


def _header_index(headers: Sequence[object]) -> dict[str, int]:
    aliases = {
        "date": ("date", "expense date", "business date"),
        "category": ("category", "expense category"),
        "description": ("description", "particulars", "details", "narration"),
        "amount": ("amount", "amount npr", "amount (npr)", "npr", "total"),
        "payment_method": ("payment method", "method", "paid by"),
        "vendor": ("vendor", "supplier", "paid to"),
        "remarks": ("remarks", "note", "notes"),
        "reference_no": ("reference", "ref", "reference no", "bill no", "invoice no"),
    }
    normalized = [str(value or "").strip().lower() for value in headers]
    result: dict[str, int] = {}
    for field, names in aliases.items():
        for index, value in enumerate(normalized):
            if value in names:
                result[field] = index
                break
    return result


def parse_expense_upload(filename: str, content: bytes) -> tuple[list[dict], list[str]]:
    lower = filename.lower()
    errors: list[str] = []
    try:
        if lower.endswith(".csv"):
            rows = [list(row) for row in csv.reader(io.StringIO(content.decode("utf-8-sig")))]
        elif lower.endswith(".xlsx"):
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            sheet = workbook.active or workbook.worksheets[0]
            rows = [list(row) for row in sheet.iter_rows(values_only=True)]
            workbook.close()
        else:
            return [], ["Only .xlsx and .csv files are accepted."]
    except Exception as exc:
        return [], [f"Could not read the file: {exc}"]

    rows = [row for row in rows if any(str(value or "").strip() for value in row)]
    if not rows:
        return [], ["The file has no data rows."]
    if len(rows) - 1 > MAX_IMPORT_ROWS:
        return [], [f"A file may contain at most {MAX_IMPORT_ROWS} expense rows."]
    indexes = _header_index(rows[0])
    if "date" in indexes and "amount" in indexes:
        data_rows = rows[1:]
    else:
        indexes = {field: i for i, field in enumerate(
            ("date", "category", "description", "amount", "payment_method", "vendor", "remarks", "reference_no")
        )}
        data_rows = rows
    parsed: list[dict] = []
    for row_number, row in enumerate(data_rows, start=2):
        def cell(field: str) -> object:
            index = indexes.get(field, -1)
            return row[index] if 0 <= index < len(row) else ""

        problems: list[str] = []
        try:
            business_date = _parse_import_date(cell("date"))
        except (ValueError, TypeError) as exc:
            business_date = ""
            problems.append(str(exc))
        category_name = str(cell("category") or "").strip()
        if not category_name:
            problems.append("Category is required")
        description = str(cell("description") or "").strip()
        if not description:
            problems.append("Description is required")
        try:
            amount = cents(dec(str(cell("amount") or "0").replace(",", "")))
            if amount <= ZERO:
                problems.append("Amount must be greater than zero")
        except (InvalidOperation, ValueError):
            amount = ZERO
            problems.append("Amount must be a number")
        parsed.append({
            "row": row_number,
            "business_date": business_date,
            "category": category_name[:100],
            "description": description[:240],
            "amount": num(amount),
            "payment_method": str(cell("payment_method") or "Cash").strip()[:40] or "Cash",
            "vendor": str(cell("vendor") or "").strip()[:160],
            "remarks": str(cell("remarks") or "").strip(),
            "reference_no": str(cell("reference_no") or "").strip()[:80],
            "errors": problems,
            "status": "invalid" if problems else "valid",
        })
    return parsed, errors


def _signature(row: dict[str, Any]) -> tuple:
    return (
        row["business_date"],
        str(row.get("category") or row.get("category_id") or "").strip().lower(),
        str(row.get("description") or "").strip().lower(),
        cents(dec(row.get("amount"))),
        str(row.get("vendor") or "").strip().lower(),
        str(row.get("reference_no") or "").strip().lower(),
    )


def validate_import_rows(db: Session, rows: list[dict]) -> dict:
    existing = {
        _signature({
            "business_date": row.business_date,
            "category": row.category.name if row.category else str(row.category_id),
            "description": row.description,
            "amount": num(row.amount),
            "vendor": row.vendor,
            "reference_no": row.reference_no,
        })
        for row in db.scalars(select(Expense))
    }
    known = {row.name.lower() for row in db.scalars(select(ExpenseCategory))}
    seen: set[tuple] = set()
    valid = 0
    duplicates = 0
    invalid = 0
    for row in rows:
        signature = _signature(row)
        reasons = list(row.get("errors") or [])
        if signature in existing or signature in seen:
            row["duplicate"] = True
            reasons.append("Duplicate of an existing or earlier imported row")
            duplicates += 1
        else:
            row["duplicate"] = False
        seen.add(signature)
        if row["category"] and row["category"].lower() not in known:
            row["new_category"] = True
        else:
            row["new_category"] = False
        row["errors"] = reasons
        row["status"] = "invalid" if reasons else "valid"
        if reasons:
            invalid += 1
        else:
            valid += 1
    return {"valid": valid, "invalid": invalid, "duplicates": duplicates, "total": len(rows)}


def save_expense_rows(
    db: Session, payload: list[dict], user: User, *, allow_closed: bool
) -> list[dict]:
    changes: list[dict] = []
    for item in payload:
        day = db.get(AccountingDay, str(item.get("business_date") or ""))
        if day and day.status == "closed" and not allow_closed:
            raise ValueError(
                f"{item['business_date']} is closed. Ask an administrator to reopen it."
            )
        category = db.get(ExpenseCategory, int(item.get("category_id") or 0))
        if category is None or not category.active:
            raise ValueError("Choose an active expense category.")
        amount = cents(dec(item.get("amount")))
        if amount <= ZERO:
            raise ValueError("Expense amount must be greater than zero.")
        business_date = parse_day(str(item.get("business_date") or ""))
        expense_id = int(item.get("id") or 0)
        values = {
            "business_date": business_date,
            "category_id": category.id,
            "description": str(item.get("description") or "").strip()[:240] or category.name,
            "amount": amount,
            "payment_method": str(item.get("payment_method") or "Cash").strip()[:40] or "Cash",
            "vendor": str(item.get("vendor") or "").strip()[:160],
            "remarks": str(item.get("remarks") or "")[:2000],
            "reference_no": str(item.get("reference_no") or "").strip()[:80],
        }
        if expense_id:
            expense = db.get(Expense, expense_id)
            if expense is None:
                raise ValueError(f"Expense #{expense_id} no longer exists.")
            original_day = db.get(AccountingDay, expense.business_date)
            if original_day and original_day.status == "closed" and not allow_closed:
                raise ValueError(
                    f"{expense.business_date} is closed. Ask an administrator to reopen it."
                )
            before = {key: getattr(expense, key) for key in values}
            for key, value in values.items():
                setattr(expense, key, value)
            expense.updated_by = user.id
            expense.updated_at = _now()
            changes.append({"action": "update", "id": expense.id, "before": before, "after": values})
        else:
            expense = Expense(
                **values,
                source="manual",
                created_by=user.id,
                created_by_name=user.username,
            )
            db.add(expense)
            db.flush()
            changes.append({"action": "create", "id": expense.id, "before": {}, "after": values})
    return changes


def save_manual_income_rows(
    db: Session, payload: list[dict], user: User, *, allow_closed: bool
) -> list[dict]:
    changes: list[dict] = []
    for item in payload:
        day = db.get(AccountingDay, str(item.get("business_date") or ""))
        if day and day.status == "closed" and not allow_closed:
            raise ValueError(
                f"{item['business_date']} is closed. Ask an administrator to reopen it."
            )
        amount = cents(dec(item.get("amount")))
        if amount <= ZERO:
            raise ValueError("Income amount must be greater than zero.")
        business_date = parse_day(str(item.get("business_date") or ""))
        income_id = int(item.get("id") or 0)
        values = {
            "business_date": business_date,
            "description": str(item.get("description") or "").strip()[:240] or "Other Income",
            "amount": amount,
            "remarks": str(item.get("remarks") or "")[:2000],
        }
        if income_id:
            income = db.get(ManualIncome, income_id)
            if income is None:
                raise ValueError(f"Income #{income_id} no longer exists.")
            original_day = db.get(AccountingDay, income.business_date)
            if original_day and original_day.status == "closed" and not allow_closed:
                raise ValueError(
                    f"{income.business_date} is closed. Ask an administrator to reopen it."
                )
            before = {key: getattr(income, key) for key in values}
            for key, value in values.items():
                setattr(income, key, value)
            income.updated_by = user.id
            income.updated_at = _now()
            changes.append({"action": "update", "id": income.id, "before": before, "after": values})
        else:
            income = ManualIncome(
                **values,
                source="manual",
                created_by=user.id,
                created_by_name=user.username,
            )
            db.add(income)
            db.flush()
            changes.append({"action": "create", "id": income.id, "before": {}, "after": values})
    return changes


def delete_expense(db: Session, expense_id: int, user: User, *, allow_closed: bool) -> dict:
    expense = db.get(Expense, expense_id)
    if expense is None:
        raise ValueError("Expense not found.")
    day = db.get(AccountingDay, expense.business_date)
    if day and day.status == "closed" and not allow_closed:
        raise ValueError("Closed days cannot be edited. Ask an administrator to reopen the day.")
    before = {
        "business_date": expense.business_date,
        "category_id": expense.category_id,
        "description": expense.description,
        "amount": num(expense.amount),
    }
    db.delete(expense)
    return {"action": "delete", "id": expense_id, "before": before, "after": {}}


def delete_manual_income(db: Session, income_id: int, user: User, *, allow_closed: bool) -> dict:
    income = db.get(ManualIncome, income_id)
    if income is None:
        raise ValueError("Income row not found.")
    day = db.get(AccountingDay, income.business_date)
    if day and day.status == "closed" and not allow_closed:
        raise ValueError("Closed days cannot be edited. Ask an administrator to reopen the day.")
    before = {
        "business_date": income.business_date,
        "description": income.description,
        "amount": num(income.amount),
    }
    db.delete(income)
    return {"action": "delete", "id": income_id, "before": before, "after": {}}


def confirm_import(db: Session, token: str, user: User, *, allow_duplicates: bool) -> dict:
    batch = db.scalar(
        select(ExpenseImportBatch).where(
            ExpenseImportBatch.token == token,
            ExpenseImportBatch.status == "preview",
        )
    )
    if batch is None:
        raise ValueError("This import preview has expired. Upload the file again.")
    rows = json.loads(batch.rows_json)
    summary = validate_import_rows(db, rows)
    imported = 0
    skipped = 0
    for row in rows:
        if row.get("errors") and not (allow_duplicates and row.get("duplicate") and len(row["errors"]) == 1):
            skipped += 1
            continue
        category = get_or_create_category(db, row["category"], user.username)
        if category is None:
            skipped += 1
            continue
        day = db.get(AccountingDay, row["business_date"])
        if day and day.status == "closed":
            skipped += 1
            continue
        db.add(Expense(
            business_date=row["business_date"],
            category_id=category.id,
            description=row["description"],
            amount=cents(dec(row["amount"])),
            payment_method=row["payment_method"] or "Cash",
            vendor=row["vendor"],
            remarks=row["remarks"],
            reference_no=row["reference_no"],
            source="import",
            created_by=user.id,
            created_by_name=user.username,
        ))
        imported += 1
    batch.status = "confirmed"
    batch.confirmed_at = _now()
    batch.summary_json = json.dumps({
        **summary, "imported": imported, "skipped": skipped,
    }, sort_keys=True)
    db.commit()
    return json.loads(batch.summary_json)
