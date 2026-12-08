# Copyright 2026 AI Memory System. All rights reserved.
"""FastAPI entry point for the Arati Hotel front-office dashboard."""

from __future__ import annotations

import logging
import os
import re
import json
import asyncio
import secrets
import unicodedata
import csv
import io
import threading
import time as _time
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from types import SimpleNamespace

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from markupsafe import escape as html_escape
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import httpx
from sqlalchemy import and_, case, func, inspect, or_, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, selectinload
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from .defaults import DEFAULT_SETTINGS
from .money import (
    BILL_TYPE_LABELS, Line, compute_totals, discount_from_input, payment_status,
)
from .nepali import amount_in_words as amount_in_words_ne, label as source_invoice_label, to_bs

from . import (
    accounting_export, accounting_service, analytics as web_analytics, auth,
    daily_closing, excel_analysis, groceries_service, income_service, models, reporting,
)
from .accounting_service import AccountingCloseScheduler
from .database import Base, SessionLocal, engine, get_db
from .seed_menu import MENU as MENU_ITEMS
from .models import (
    AuditLog, CatalogItem, DailyReport, FuturePayment, Guest, HotelSetting, Invoice, InvoiceItem,
    Kot, MenuItem, Order, Payment, Refund, Reservation, Room, RoomCharge, Stay,
    User, UserSession,
)
from .services import guest_service, invoice_service
from .services.reservation_service import (
    lock_reservation, lock_room, transition_reservation, transition_stay,
)
from zoneinfo import ZoneInfo
BUSINESS_TZ_LOCAL = ZoneInfo("Asia/Kathmandu")

_log = logging.getLogger("webapp")
from .orders import (
    FULFILMENT_LABELS, KIND_LABELS, OPEN_STATUSES, ORDER_STATUSES, STATUS_BADGES,
    STATUS_LABELS, can_transition, item_summary, next_status,
)
from .services import BUSINESS_TZ, amount_in_words, collect_payment, local_now, money
from .ui import toast_event, toast_from_request, toast_url


ROOT = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(ROOT / "templates"))

# The development database can contain rows created by the automated test
# suites (generated room numbers, "Analytics test guest", etc.). They are real
# database rows, but they must never leak into the front-office UI. These
# helpers keep operational views clean without deleting any accounting data.
_TEST_ROOM_NUMBER = re.compile(r"^[A-Za-z][0-9a-fA-F]{6}$")
_TEST_ROOM_TYPE = re.compile(r"\b(test|updated)\b", re.IGNORECASE)
_TEST_GUEST_NAME = re.compile(
    r"(\btest\b|analytics|print test|draft lifecycle|booked guest|cancellation guest|"
    r"ledger guest|draft owner|new unique guest|protected guest|updated guest|"
    r"other guest|reserved guest|payment methods|receipt guest|room ops|void me|"
    r"next guest)",
    re.IGNORECASE,
)
_TEST_HEX_SUFFIX = re.compile(r"\s[0-9a-f]{4,6}$", re.IGNORECASE)
_TEST_INVOICE_PREFIX = re.compile(
    r"^(TEST|RCPT|LEDGE|REPOR|ANALY|OTHER|METHO|GUEST|DRAFT)", re.IGNORECASE
)


def _is_demo_room(room: Room | None) -> bool:
    if room is None:
        return False
    number = (room.number or "").strip()
    kind = (room.type or "").strip()
    return bool(_TEST_ROOM_NUMBER.match(number) or _TEST_ROOM_TYPE.search(kind))


def _is_demo_guest(guest: Guest | None) -> bool:
    if guest is None:
        return False
    name = (guest.name or "").strip()
    if not name:
        return False
    if _TEST_GUEST_NAME.search(name) or _TEST_HEX_SUFFIX.search(name):
        return True
    return False


def _is_demo_invoice(invoice: Invoice | None) -> bool:
    if invoice is None:
        return False
    if _TEST_INVOICE_PREFIX.match((invoice.invoice_number or "").strip()):
        return True
    return _is_demo_guest(invoice.guest) or _is_demo_room(invoice.room)


def _form_text(form, key: str, default: str = "") -> str:
    """Read a text field without accidentally treating an uploaded file as text."""
    value = form.get(key, default)
    if value is None:
        return default
    if not isinstance(value, str):
        raise HTTPException(422, f"Invalid value for {key.replace('_', ' ')}.")
    return value


def _receipt_money(value: object) -> str:
    """The Tkinter receipt prints bare amounts; the currency symbol goes on TOTAL."""
    try:
        return f"{float(value or 0):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _document_directory(kind: str) -> Path:
    base = Path(os.getenv("ARATI_WEB_DOCUMENT_DIRECTORY", str(ROOT / "data"))).resolve()
    directory = base / kind
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _save_pdf_copy(pdf: bytes, kind: str, filename: str) -> Path:
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", filename).strip("-._") or "document.pdf"
    target = _document_directory(kind) / safe_name
    temporary = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    temporary.write_bytes(pdf)
    temporary.replace(target)
    return target


templates.env.globals["receipt_money"] = _receipt_money
templates.env.globals["money"] = money
templates.env.globals["amount_in_words"] = amount_in_words


def billing_label(key: str, language: str) -> str:
    language_code = "ne" if language.lower() in {"ne", "nepali"} else "en"
    return source_invoice_label(key, language_code)


templates.env.globals["billing_label"] = billing_label
templates.env.globals["amount_in_words_ne"] = amount_in_words_ne


def vat_taxable_base(vat_amount, vat_rate) -> Decimal:
    """Reverse the VAT amount back to its taxable base, rounded to paisa."""
    try:
        rate = Decimal(str(vat_rate or 0))
        vat = Decimal(str(vat_amount or 0))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0.00")
    if rate <= 0:
        return Decimal("0.00")
    return (vat * Decimal("100") / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def pad_money(value) -> str:
    """Summary totals with thousands separators and always two paisa digits."""
    try:
        amount = Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        amount = Decimal("0.00")
    return f"{amount:,.2f}"


def rs_ps(value) -> tuple[str, str]:
    """Split an amount into the (rupees, paisa) columns of the print layout."""
    try:
        paisa_total = int(
            (Decimal(str(value or 0)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
    except (InvalidOperation, ValueError, TypeError):
        paisa_total = 0
    sign = "-" if paisa_total < 0 else ""
    rupees, paisa = divmod(abs(paisa_total), 100)
    return f"{sign}{rupees:,}", f"{paisa:02d}"


def bs_date_slashes(value) -> str:
    """Bikram Sambat date as YYYY/MM/DD, or blank when unavailable."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        iso = value.isoformat()
    else:
        iso = str(value)[:10]
    converted = to_bs(iso)
    if not converted:
        return ""
    return converted[0].replace("-", "/")


templates.env.globals["vat_taxable_base"] = vat_taxable_base
templates.env.globals["pad_money"] = pad_money
templates.env.globals["rs_ps"] = rs_ps
templates.env.globals["bs_date_slashes"] = bs_date_slashes


def local_datetime(value: datetime | None, fmt: str = "%d %b · %H:%M") -> str:
    if value is None:
        return "—"
    value = value.replace(tzinfo=timezone.utc).astimezone(BUSINESS_TZ)
    return value.strftime(fmt)


templates.env.globals["local_datetime"] = local_datetime
templates.env.globals["local_now"] = local_now

PAYMENT_METHODS = ("Cash", "Card", "eSewa", "Khalti", "Fonepay", "Bank Transfer", "Room Credit")
REFUND_REASONS = (
    "Service not delivered",
    "Guest overcharged",
    "Booking cancelled",
    "Courtesy / goodwill",
    "Other (see note)",
)
ADJUSTMENT_REASONS = (
    "Correct earlier entry",
    "Goodwill credit",
    "Service charge waiver",
    "Other (see note)",
)


def _is_production() -> bool:
    return os.getenv("ARATI_ENV", "development").strip().lower() == "production"


def _session_secret() -> str:
    """Never fall back to a shared, committed secret.

    A public default key lets anyone forge a session cookie holding
    ``{"user_id": 1}`` and become the administrator. In production a real
    secret is mandatory; in development a per-process random secret is used,
    which only means sessions do not survive a restart.
    """
    configured = os.getenv("ARATI_WEB_SECRET", "").strip()
    if configured and configured != "change-this-development-secret-before-deploying":
        return configured
    if _is_production():
        raise RuntimeError(
            "Set a strong ARATI_WEB_SECRET (32+ characters) before production startup."
        )
    return secrets.token_hex(32)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if _is_production() and not os.getenv("ARATI_WEB_SECRET", "").strip():
        raise RuntimeError("Set a strong ARATI_WEB_SECRET before production startup.")
    upgrade_database()
    try:
        _seed_menu_cards()
    except Exception:  # noqa: BLE001 - seeding must never block startup
        _log.warning("menu card seeding skipped", exc_info=True)
    scheduler = None
    if os.getenv("ARATI_WEB_DAILY_CLOSE_ENABLED", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }:
        scheduler = daily_closing.DailyCloseScheduler(SessionLocal)
        scheduler.start()
    accounting_scheduler = None
    if os.getenv("ARATI_WEB_ACCOUNTING_CLOSE_ENABLED", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }:
        accounting_scheduler = AccountingCloseScheduler(_auto_extend_overdue_stays)
        accounting_scheduler.start()
    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.stop()
        if accounting_scheduler is not None:
            accounting_scheduler.stop()


def upgrade_database(bind=engine) -> None:
    """Create Web tables and add Tinker-compatible fields without dropping data."""
    Base.metadata.create_all(bind=bind)
    additions = {
        "users": {
            "must_change_password": "BOOLEAN NOT NULL DEFAULT 0",
            "session_version": "INTEGER NOT NULL DEFAULT 0",
            "created_at": "DATETIME",
        },
        "guests": {
            "address": "VARCHAR(240) NOT NULL DEFAULT ''",
            "pan_vat_number": "VARCHAR(80) NOT NULL DEFAULT ''",
            "customer_type": "VARCHAR(30) NOT NULL DEFAULT 'individual'",
            "active": "BOOLEAN NOT NULL DEFAULT 1",
            "created_at": "DATETIME",
        },
        "rooms": {
            "active": "BOOLEAN NOT NULL DEFAULT 1",
            "room_type_item_id": "INTEGER REFERENCES catalog_items(id)",
            "nightly_rate_override": "BOOLEAN NOT NULL DEFAULT 1",
        },
        "reservations": {
            "room_number": "VARCHAR(20) NOT NULL DEFAULT ''",
            "guest_name": "VARCHAR(160) NOT NULL DEFAULT ''",
            "guest_phone": "VARCHAR(40) NOT NULL DEFAULT ''",
            "guest_email": "VARCHAR(180) NOT NULL DEFAULT ''",
            "guest_address": "VARCHAR(240) NOT NULL DEFAULT ''",
            "guest_pan": "VARCHAR(80) NOT NULL DEFAULT ''",
            "nightly_rate": "NUMERIC(12, 2) NOT NULL DEFAULT 0",
            "deposit": "NUMERIC(12, 2) NOT NULL DEFAULT 0",
            "source": "VARCHAR(80) NOT NULL DEFAULT 'front desk'",
            "notes": "TEXT NOT NULL DEFAULT ''",
            "cancel_reason": "TEXT NOT NULL DEFAULT ''",
            "business_date": "VARCHAR(20) NOT NULL DEFAULT ''",
            "created_at": "DATETIME",
            "user_id": "INTEGER REFERENCES users(id)",
            "idempotency_key": "VARCHAR(80)",
            "booking_group_id": "VARCHAR(80)",
            "deposit_status": "VARCHAR(30) NOT NULL DEFAULT 'unapplied'",
            "pre_checkin_room_status": "VARCHAR(30) NOT NULL DEFAULT 'available'",
            "pre_checkin_housekeeping_status": "VARCHAR(30) NOT NULL DEFAULT 'clean'",
        },
        "stays": {
            "reservation_id": "INTEGER REFERENCES reservations(id)",
            "room_number": "VARCHAR(20) NOT NULL DEFAULT ''",
            "invoice_number": "VARCHAR(40) NOT NULL DEFAULT ''",
            "guest_name": "VARCHAR(160) NOT NULL DEFAULT ''",
            "guest_phone": "VARCHAR(40) NOT NULL DEFAULT ''",
            "guest_email": "VARCHAR(180) NOT NULL DEFAULT ''",
            "guest_address": "VARCHAR(240) NOT NULL DEFAULT ''",
            "guest_pan": "VARCHAR(80) NOT NULL DEFAULT ''",
            "expected_checkout": "DATETIME",
            "checkout_key": "VARCHAR(100)",
            "nights": "INTEGER NOT NULL DEFAULT 1",
            "nightly_rate": "NUMERIC(12, 2) NOT NULL DEFAULT 0",
            "business_date": "VARCHAR(20) NOT NULL DEFAULT ''",
            "created_at": "DATETIME",
            "user_id": "INTEGER REFERENCES users(id)",
        },
        "invoices": {
            "invoice_type": "VARCHAR(30) NOT NULL DEFAULT 'Tax Invoice'",
            "language": "VARCHAR(20) NOT NULL DEFAULT 'English'",
            "copy_type": "VARCHAR(30) NOT NULL DEFAULT 'Customer Copy'",
            "payment_terms": "VARCHAR(60) NOT NULL DEFAULT 'Due on Check-out'",
            "notes": "TEXT NOT NULL DEFAULT ''", "vat_amount": "NUMERIC(12, 2) NOT NULL DEFAULT 0",
            "subtotal": "NUMERIC(12, 2) NOT NULL DEFAULT 0",
            "check_in": "DATETIME", "check_out": "DATETIME", "nights": "INTEGER NOT NULL DEFAULT 1",
            "created_at": "DATETIME",
            "bill_date": "VARCHAR(20) NOT NULL DEFAULT ''",
            "guest_name": "VARCHAR(160) NOT NULL DEFAULT ''",
            "guest_phone": "VARCHAR(40) NOT NULL DEFAULT ''",
            "guest_address": "VARCHAR(240) NOT NULL DEFAULT ''",
            "guest_pan": "VARCHAR(80) NOT NULL DEFAULT ''",
            "room_number": "VARCHAR(20) NOT NULL DEFAULT ''",
            "item_discount": "NUMERIC(12, 2) NOT NULL DEFAULT 0",
            "net_subtotal": "NUMERIC(12, 2) NOT NULL DEFAULT 0",
            "taxable_net": "NUMERIC(12, 2) NOT NULL DEFAULT 0",
            "service_charge_rate": "NUMERIC(7, 3) NOT NULL DEFAULT 0",
            "service_charge": "NUMERIC(12, 2) NOT NULL DEFAULT 0",
            "vat_rate": "NUMERIC(7, 3) NOT NULL DEFAULT 0",
            "payment_method": "VARCHAR(40) NOT NULL DEFAULT 'Cash'",
            "prepared_by": "VARCHAR(80) NOT NULL DEFAULT ''",
            "received_by": "VARCHAR(80) NOT NULL DEFAULT ''",
            "customer_type": "VARCHAR(30) NOT NULL DEFAULT 'individual'",
            "is_draft": "BOOLEAN NOT NULL DEFAULT 0",
            "bill_type": "VARCHAR(30) NOT NULL DEFAULT 'tax'",
            "copy_label": "VARCHAR(80) NOT NULL DEFAULT ''",
            "checkout_key": "VARCHAR(100)",
            "submission_key": "VARCHAR(100)",
            "user_id": "INTEGER REFERENCES users(id)",
        },
        "invoice_items": {
            "room_charge_id": "INTEGER REFERENCES room_charges(id)",
            "discount_amount": "NUMERIC(12, 2) NOT NULL DEFAULT 0",
            "vat_amount": "NUMERIC(12, 2) NOT NULL DEFAULT 0",
            "item_code": "VARCHAR(80) NOT NULL DEFAULT ''",
            "category": "VARCHAR(30) NOT NULL DEFAULT 'food'",
            "unit": "VARCHAR(30) NOT NULL DEFAULT 'pcs'",
            "taxable": "BOOLEAN NOT NULL DEFAULT 1",
            "kot_id": "INTEGER REFERENCES kots(id)",
        },
        "catalog_items": {
            "item_code": "VARCHAR(80) NOT NULL DEFAULT ''",
            "unit": "VARCHAR(30) NOT NULL DEFAULT 'pcs'",
            "taxable": "BOOLEAN NOT NULL DEFAULT 1",
            "sort_order": "INTEGER NOT NULL DEFAULT 0",
            "menu_group": "VARCHAR(80) NOT NULL DEFAULT ''",
        },
        "kots": {
            "room_id": "INTEGER REFERENCES rooms(id)",
            "room_number": "VARCHAR(20) NOT NULL DEFAULT ''",
            "idempotency_key": "VARCHAR(100)",
            "issued_by_name": "VARCHAR(160) NOT NULL DEFAULT ''",
            "cut_at": "DATETIME",
            "cut_by_id": "INTEGER REFERENCES users(id)",
        },
        "room_charges": {
            "kot_id": "INTEGER REFERENCES kots(id)",
            "idempotency_key": "VARCHAR(100)",
        },
        "refunds": {
            "idempotency_key": "VARCHAR(100)",
        },
        "payments": {
            "invoice_number": "VARCHAR(40) NOT NULL DEFAULT ''",
            "business_date": "VARCHAR(20) NOT NULL DEFAULT ''",
            "created_at": "DATETIME",
            "user_id": "INTEGER REFERENCES users(id)",
            "entry_type": "VARCHAR(30) NOT NULL DEFAULT 'payment'",
            "idempotency_key": "VARCHAR(100)",
            "reversal_of_id": "INTEGER REFERENCES payments(id)",
        },
        "orders": {
            "business_date": "VARCHAR(20) NOT NULL DEFAULT ''",
        },
        "user_sessions": {
            "session_id": "VARCHAR(128) NOT NULL",
            "user_id": "INTEGER NOT NULL REFERENCES users(id)",
            "ip_address": "VARCHAR(45) NOT NULL DEFAULT ''",
            "user_agent": "VARCHAR(512) NOT NULL DEFAULT ''",
            "created_at": "DATETIME NOT NULL",
            "last_seen_at": "DATETIME NOT NULL",
            "revoked_at": "DATETIME",
            "revoked_by_id": "INTEGER REFERENCES users(id)",
            "revoked_reason": "TEXT NOT NULL DEFAULT ''",
        },
    }
    with bind.begin() as connection:
        for table, columns in additions.items():
            present = {column["name"] for column in inspect(connection).get_columns(table)}
            for name, declaration in columns.items():
                if name not in present:
                    connection.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {declaration}'))

    try:
        with Session(bind=bind) as db:
            db.execute(
                text(
                    'CREATE UNIQUE INDEX IF NOT EXISTS ix_user_sessions_sessionid_userid '
                    'ON "user_sessions" ("session_id", "user_id")'
                )
            )
            db.commit()
    except Exception:
        # The index only exists when the schema was created by this app's
        # migrations; older installs may have conflicts — startup must not
        # die for a best-effort index, but the reason still needs a trace.
        _log.warning("user_sessions index creation skipped", exc_info=True)

    # Relaxed constraints repairs pre-1.0 databases; business-day backfill
    # gives every row a local calendar day for the day-wise calendar.
    _relax_stale_not_null(bind)
    _backfill_business_dates(bind)
    # Day-wise lookups (calendar, reports) run on every refresh; keep them
    # indexed even on databases upgraded in place, where create_all never
    # adds the index for ALTER-added columns.
    with bind.begin() as connection:
        for _table, _column in (
            ("reservations", "business_date"), ("reservations", "booking_group_id"),
            ("stays", "business_date"),
            ("orders", "business_date"), ("invoices", "bill_date"),
            ("kots", "room_id"), ("kots", "room_number"), ("kots", "cut_by_id"),
            ("room_charges", "kot_id"),
        ):
            if _column in {info["name"] for info in inspect(connection).get_columns(_table)}:
                connection.execute(text(
                    f'CREATE INDEX IF NOT EXISTS "ix_{_table}_{_column}" '
                    f'ON "{_table}" ("{_column}")'
                ))
        for _table, _column in (
            ("reservations", "idempotency_key"),
            ("invoices", "checkout_key"),
            ("invoices", "submission_key"),
            ("stays", "checkout_key"),
            ("payments", "idempotency_key"),
            ("refunds", "idempotency_key"),
            ("payments", "reversal_of_id"),
            ("kots", "idempotency_key"),
            ("invoice_items", "room_charge_id"),
            ("room_charges", "idempotency_key"),
        ):
            if _column in {info["name"] for info in inspect(connection).get_columns(_table)}:
                connection.execute(text(
                    f'CREATE UNIQUE INDEX IF NOT EXISTS "uq_{_table}_{_column}" '
                    f'ON "{_table}" ("{_column}") WHERE "{_column}" IS NOT NULL'
                ))
        # A previous check-in path created running folios with is_draft=1 but
        # status=issued. Normalize those rows so they cannot appear as sales.
        connection.execute(text(
            "UPDATE invoices SET status = 'draft' "
            "WHERE is_draft = 1 AND status NOT IN ('draft', 'void')"
        ))

    try:
        with Session(bind=bind) as _db:
            accounting_service.seed_expense_categories(_db)
    except Exception:
        _log.warning("expense category seeding skipped", exc_info=True)


def _relax_stale_not_null(bind=engine) -> None:
    """Rebuild pre-1.0 tables whose columns are still declared NOT NULL.

    Old installs were created when ``stays.check_out`` (checked-in rooms have
    no departure yet), ``reservations.room_id`` / ``reservations.guest_id``
    (a walk-in booking without a room) and ``payments.invoice_id`` (a direct
    ledger payment) were required. The current models make them nullable, so
    every new check-in failed with ``NOT NULL constraint failed: stays.check_out``
    and no room bill could ever be issued. SQLite cannot ALTER a constraint,
    so the affected table is rebuilt in place, copying every row and index.
    """
    targets = {
        "stays": {"check_out"},
        "reservations": {"room_id", "guest_id"},
        "payments": {"invoice_id"},
    }
    for table, columns in targets.items():
        try:
            rows = []
            with bind.begin() as connection:
                rows = connection.execute(
                    text(f'PRAGMA table_info("{table}")')
                ).fetchall()
                names = [row[1] for row in rows]
                if not names or not set(columns) <= set(names):
                    continue
                stale = [row for row in rows if row[1] in columns and row[3]]
                if not stale:
                    continue
                # Column SQL is regenerated from PRAGMA info; unchanged
                # columns keep type, nullability, default and PK flags.
                definitions = []
                for _cid, name, type_, notnull, default, pk in rows:
                    if name in columns:
                        notnull = 0
                    if pk:
                        definitions.append(f'"{name}" {type_} NOT NULL PRIMARY KEY'.strip())
                    else:
                        line = f'"{name}" {type_}'.strip()
                        if notnull:
                            line += " NOT NULL"
                        if default is not None:
                            line += f" DEFAULT {default}"
                        definitions.append(line)
                temp_table = f"{table}_nullable_rebuild"
                connection.execute(text(f'DROP TABLE IF EXISTS "{temp_table}"'))
                connection.execute(
                    text(f'CREATE TABLE "{temp_table}" ({", ".join(definitions)})')
                )
                connection.execute(
                    text(f'INSERT INTO "{temp_table}" SELECT * FROM "{table}"')
                )
            # Secondary indexes are tied to the old table; rebuild them after
            # the swap. The swap needs its own connection so the PRAGMA is
            # not swallowed by an open transaction.
            with bind.begin() as connection:
                indexes = connection.execute(
                    text(
                        "SELECT name, sql FROM sqlite_master "
                        "WHERE type = 'index' AND tbl_name = :table AND sql IS NOT NULL"
                    ),
                    {"table": table},
                ).fetchall()
                connection.execute(text('PRAGMA foreign_keys=OFF'))
                connection.execute(text(f'DROP TABLE "{table}"'))
                connection.execute(text(f'ALTER TABLE "{temp_table}" RENAME TO "{table}"'))
                for _name, sql in indexes:
                    connection.execute(text(sql))
                connection.execute(text('PRAGMA foreign_keys=ON'))
            _log.info("Relaxed schema constraint on %s.%s", table, columns)
        except Exception:
            _log.exception("Could not relax NOT NULL constraint on %s — check-in may keep failing", table)


def _backfill_business_dates(bind=engine) -> None:
    """Give every row a local (Asia/Kathmandu) business day so the day-wise
    calendar can always find its data. Missing values are derived from the
    nearest timestamp column each record carries."""
    with Session(bind=bind) as db:
        changed = False
        for reservation in db.scalars(
            select(Reservation).where(Reservation.business_date == "")
        ).all():
            stamp = reservation.created_at or reservation.check_in
            if stamp is not None:
                reservation.business_date = _business_date(stamp).isoformat()
                changed = True
        for stay in db.scalars(select(Stay).where(Stay.business_date == "")).all():
            stamp = stay.check_in
            if stamp is not None:
                stay.business_date = _business_date(stamp).isoformat()
                changed = True
        for order in db.scalars(select(Order).where(Order.business_date == "")).all():
            stamp = order.created_at or order.closed_at
            if stamp is not None:
                order.business_date = _business_date(stamp).isoformat()
                changed = True
        for invoice in db.scalars(select(Invoice).where(Invoice.bill_date == "")).all():
            stamp = invoice.issue_date
            if stamp is not None:
                invoice.bill_date = _business_date(stamp).isoformat()
                changed = True
        for payment in db.scalars(select(Payment).where(Payment.business_date == "")).all():
            stamp = payment.created_at or payment.paid_at
            if stamp is not None:
                payment.business_date = _business_date(stamp).isoformat()
                changed = True
        for refund in db.scalars(select(Refund).where(Refund.business_date == "")).all():
            stamp = refund.created_at or refund.refunded_at
            if stamp is not None:
                refund.business_date = _business_date(stamp).isoformat()
                changed = True
        for charge in db.scalars(select(RoomCharge).where(RoomCharge.charge_date == "")).all():
            stamp = charge.created_at
            if stamp is not None:
                charge.charge_date = _business_date(stamp).isoformat()
                changed = True
        if changed:
            db.commit()

    with Session(bind=bind) as db:
        for room in db.scalars(select(Room).where(Room.room_type_item_id.is_(None))).all():
            room_type = room.type.strip() or "Unspecified"
            item = db.scalar(
                select(CatalogItem)
                .where(
                    CatalogItem.category == "room",
                    func.lower(CatalogItem.name) == room_type.lower(),
                )
                .order_by(CatalogItem.active.desc(), CatalogItem.id)
            )
            if item is None:
                item = CatalogItem(
                    name=room_type,
                    category="room",
                    rate=room.nightly_rate,
                    unit="night",
                    taxable=True,
                )
                db.add(item)
                db.flush()
            room.type = item.name
            room.room_type_item = item
            room.nightly_rate_override = room.nightly_rate != item.rate
        db.commit()


_docs_enabled = not _is_production() or os.getenv("ARATI_WEB_DOCS", "0").strip().lower() in {"1", "true", "yes", "on"}
class _GZipExceptStream(GZipMiddleware):
    """Compress text responses but never the KOT event stream.

    GZip holds bytes until its compressor emits output, which would stall live
    kitchen updates; SSE payloads are tiny anyway.
    """

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].endswith("/stream"):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


app = FastAPI(
    title="Arati Hotel · Khandbari",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)
app.add_middleware(
    SessionMiddleware,
    secret_key=_session_secret(),
    session_cookie="arati_session",
    max_age=60 * 60 * 10,
    same_site="lax",
    https_only=os.getenv("ARATI_WEB_HTTPS", "1" if _is_production() else "0") == "1",
)
app.add_middleware(_GZipExceptStream, minimum_size=500, compresslevel=6)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Browser-enforced hardening for every response.

    CSP keeps 'unsafe-inline'/'unsafe-eval' because the UI ships inline
    handlers and the Alpine/Tailwind CDN builds compile expressions at
    runtime; self-hosting those assets is the follow-up that lets us
    tighten it. Iframes are refused outright, which removes clickjacking
    as a way around CSRF.
    """
    response = await call_next(request)
    headers = response.headers
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'",
    )
    if request.url.scheme == "https" or os.getenv("ARATI_WEB_HTTPS") == "1":
        headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if "text/html" in headers.get("content-type", ""):
        # Guest data must not be restorable from the browser cache after logout.
        headers.setdefault("Cache-Control", "no-store")
    return response


app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")


@app.exception_handler(HTTPException)
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    is_htmx = request.headers.get("HX-Request") == "true"
    accepts_html = "text/html" in request.headers.get("Accept", "")

    if exc.status_code == 303 and exc.headers and "Location" in exc.headers:
        loc = exc.headers["Location"]
        if is_htmx:
            return Response(status_code=200, headers={"HX-Redirect": loc})
        return RedirectResponse(url=loc, status_code=303)

    detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    safe_detail = html_escape(detail)

    if is_htmx:
        html = f"""<div role="alert" class="rounded-xl border border-red-200 bg-red-50 p-4 text-sm font-semibold text-red-800 shadow-sm mb-3">
            <div class="flex items-center gap-2"><i class="ph ph-warning-circle"></i><span>{safe_detail}</span></div>
        </div>"""
        return HTMLResponse(content=html, status_code=exc.status_code)

    if accepts_html:
        html = _error_page(exc.status_code, safe_detail)
        return HTMLResponse(content=html, status_code=exc.status_code)

    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


def _error_page(status_code: int, safe_detail: str) -> str:
    """Solo-brand friendly error card, shared by every non-HTMX error path."""
    glyph = {404: "map-triangle-x", 403: "shield-warning", 422: "list-magnifying-glass"}.get(
        status_code, "lifebuoy",
    )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Error {status_code}</title>
<script src="https://cdn.tailwindcss.com"></script><link rel="stylesheet" href="/static/phosphor/style.css">
<style>body{{font-family:Inter,'Noto Sans Devanagari',ui-sans-serif,system-ui,sans-serif}}</style>
</head><body class="min-h-screen grid place-items-center p-6" style="background:linear-gradient(160deg,#F7F1DE 0%,#EFE7CF 100%);">
<div class="max-w-md w-full rounded-2xl p-8 text-center" style="background:var(--color-surface);border:1px solid rgba(212,201,168,.6);box-shadow:0 12px 32px rgba(27,58,42,.10);">
<div class="mx-auto mb-4 grid h-14 w-14 place-items-center rounded-2xl" style="background:rgba(125,155,122,.18);color:#1B3A2A;">
<i class="ph {glyph}" style="font-size:1.75rem;"></i></div>
<h1 class="text-3xl font-extrabold tracking-tight" style="color:var(--color-primary);">{status_code}</h1>
<p class="mt-2 text-sm" style="color:var(--color-text-secondary);">{safe_detail}</p>
<a href="/dashboard" class="mt-6 inline-flex items-center gap-2 rounded-xl px-4 py-2 text-sm font-bold no-underline" style="background:var(--color-primary);color:#fff;">Continue<i class="ph ph-arrow-right"></i></a>
</div></body></html>"""


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Path/query/type conversion failures (``/invoices/abc/pdf``) answered
    politely for HTML, HTMX, and API consumers alike instead of a raw 422."""
    _log.warning("Validation rejected: %s %s — %s", request.method, request.url.path, exc.errors()[:3])
    return await http_exception_handler(
        request,
        HTTPException(422, "That record reference is not valid. Go back and pick it again."),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Last line of defence: nothing from this app ever reaches the guest.

    The full traceback goes to the server log with the request path; the user
    gets the same calm brand treatment the HTTPException path uses, with a
    message that never leaks internals.
    """
    _log.exception("Unhandled error on %s %s", request.method, request.url.path)
    return await http_exception_handler(
        request,
        HTTPException(500, "Something went wrong on our side. The details were logged; please try again in a moment."),
    )


def csrf(request: Request) -> str:
    value = request.session.get("csrf")
    if not value:
        value = secrets.token_urlsafe(32)
        request.session["csrf"] = value
    return value


def check_csrf(request: Request, submitted: str | None) -> None:
    expected = request.session.get("csrf", "")
    if not expected or not isinstance(submitted, str) or not secrets.compare_digest(expected, submitted):
        raise HTTPException(status_code=403, detail="Your form expired. Refresh the page and try again.")


STAFF_ALLOWED_SECTIONS = (
    "/dashboard", "/orders", "/billing", "/invoices", "/payments", "/income-expenses", "/groceries",
    "/menu", "/rooms", "/reservations", "/customers", "/kots", "/mobile", "/kitchen", "/calendar",
    "/password/change",
)


def user_or_redirect(request: Request, db: Session) -> User:
    user = auth.current_user(request, db)
    if user.must_change_password and request.url.path != "/password/change":
        raise HTTPException(303, headers={"Location": "/password/change"})
    if user.role != "admin":
        path = request.url.path
        if not any(path == section or path.startswith(f"{section}/") for section in STAFF_ALLOWED_SECTIONS):
            raise HTTPException(
                403,
                "Staff accounts can only access the Operations and Finance sections.",
            )
    return user


def header_dates() -> dict:
    """English + Bikram Sambat dates for the sticky header banner."""
    now_local = local_now()
    english = now_local.strftime("%A, %d %B %Y")
    bs = to_bs(now_local.date().isoformat())
    return {"english": english, "nepali": bs[1] if bs else "", "short": bs[0] if bs else ""}


def render(request: Request, template: str, db: Session, context: dict | None = None,
           status_code: int = 200, headers: dict | None = None) -> HTMLResponse:
    values = {"request": request, "current_user": None, "csrf_token": csrf(request),
              "header_dates": header_dates(), "server_toast": toast_from_request(request)}
    if request.session.get("user_id"):
        values["current_user"] = db.get(User, request.session["user_id"])
    if context:
        values.update(context)
    return templates.TemplateResponse(request=request, name=template, context=values,
                                      status_code=status_code, headers=headers)


def business_window(day):
    start_local = datetime.combine(day, time.min, BUSINESS_TZ)
    end_local = start_local + timedelta(days=1)
    return (start_local.astimezone(timezone.utc).replace(tzinfo=None),
            end_local.astimezone(timezone.utc).replace(tzinfo=None))


def _sync_stay_invoice_extension(
    db: Session, stay: Stay, room: Room, invoice: Invoice,
    start_checkout: datetime, end_checkout: datetime, *,
    label: str, now_utc: datetime,
) -> None:
    """Append auditable room-night lines and keep the linked invoice balanced."""
    due_day = _business_date(start_checkout)
    end_day = _business_date(end_checkout)
    rate = Decimal(str(stay.nightly_rate or room.nightly_rate or 0)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP,
    )
    while due_day < end_day:
        description = f"{label} — Room {room.number} (night of {due_day.isoformat()})"
        if not any(item.description == description for item in invoice.items):
            db.add(InvoiceItem(
                invoice_id=invoice.id, description=description,
                quantity=Decimal("1.00"), unit_price=rate, rate=rate,
                amount=rate, discount_amount=Decimal("0.00"),
                vat_amount=Decimal("0.00"), category="room", unit="night",
                taxable=True, business_date=due_day, added_at=now_utc,
            ))
        due_day += timedelta(days=1)
    invoice.check_out = end_checkout
    invoice.nights = stay.nights
    invoice.updated_at = now_utc
    invoice_service.recalc_invoice_totals(db, invoice)
    if not invoice.is_draft:
        if Decimal(str(invoice.balance or 0)) <= 0:
            invoice.status = "paid"
        elif Decimal(str(invoice.paid_amount or 0)) > 0:
            invoice.status = "partial"
        else:
            invoice.status = "issued"


def _invoice_linked_to_stay(db: Session, stay: Stay) -> Invoice | None:
    """Resolve the shared folio by its stored invoice number, including multi-room stays."""
    if stay.invoice_number:
        return db.scalar(select(Invoice).where(
            Invoice.invoice_number == stay.invoice_number, Invoice.status != "void",
        ))
    return db.scalar(select(Invoice).where(
        Invoice.stay_id == stay.id, Invoice.status != "void",
    ).order_by(Invoice.id.desc()).limit(1))


def _sync_stay_charges_to_invoice(db: Session, stay: Stay, invoice: Invoice) -> int:
    """Ensure every folio charge is represented once on its linked receipt.

    Older receipts may already contain the charge as a plain line. Match those
    rows first and attach a stable FK; only append genuinely missing charges.
    """
    if invoice.status == "void":
        return 0
    charges = db.scalars(
        select(RoomCharge).where(RoomCharge.stay_id == stay.id).order_by(RoomCharge.id)
    ).all()
    if not charges:
        return 0
    db.refresh(invoice, attribute_names=["items"])
    items = list(invoice.items)
    claimed: set[int] = set()
    added = 0
    for charge in charges:
        if charge.id is None:
            continue
        linked = db.scalar(
            select(InvoiceItem.id).where(InvoiceItem.room_charge_id == charge.id)
        )
        if linked is not None:
            continue
        quantity = Decimal(str(charge.quantity or 0)).quantize(Decimal("0.01"))
        rate = Decimal(str(charge.unit_price or 0)).quantize(Decimal("0.01"))
        match = next((item for item in items if
            item.id not in claimed and item.room_charge_id is None
            and item.description == charge.description
            and Decimal(str(item.quantity or 0)).quantize(Decimal("0.01")) == quantity
            and Decimal(str(item.rate or item.unit_price or 0)).quantize(Decimal("0.01")) == rate
            and (item.category or "").lower() == (charge.category or "").lower()
        ), None)
        if match is not None:
            match.room_charge_id = charge.id
            if charge.kot_id is not None:
                match.kot_id = charge.kot_id
            claimed.add(match.id)
            continue
        line = Line(
            description=charge.description, qty=float(quantity),
            unit_price=float(rate), taxable=True, category=charge.category or "service",
        )
        line_totals = compute_totals(
            [line], service_charge_rate=0,
            vat_rate=float(invoice.vat_rate or 0),
            bill_type=invoice.bill_type or "tax",
        )
        db.add(InvoiceItem(
            invoice_id=invoice.id, room_charge_id=charge.id, kot_id=charge.kot_id,
            description=charge.description, quantity=quantity,
            unit_price=rate, rate=rate,
            amount=Decimal(str(line.total)) + Decimal(str(line_totals.vat)),
            discount_amount=Decimal("0.00"),
            vat_amount=Decimal(str(line_totals.vat)),
            category=charge.category or "service", unit="pcs", taxable=True,
            business_date=(date.fromisoformat(charge.charge_date)
                           if charge.charge_date and _valid_iso_date(charge.charge_date) else None),
            added_at=charge.created_at, added_by_id=charge.user_id,
        ))
        added += 1
    if added:
        invoice_service.recalc_invoice_totals(db, invoice)
        if not invoice.is_draft:
            invoice.status = (
                "paid" if Decimal(str(invoice.balance or 0)) <= 0
                else "partial" if Decimal(str(invoice.paid_amount or 0)) > 0
                else "issued"
            )
    return added


def _valid_iso_date(value: str) -> bool:
    try:
        date.fromisoformat(value)
        return True
    except (TypeError, ValueError):
        return False


def _auto_extend_overdue_stays(db: Session, now_local=None) -> int:
    """Extend checked-in stays one night at a time after their checkout time.

    The expected checkout is the idempotency cursor: once a night is extended,
    it advances by one day, so subsequent dashboard/room refreshes cannot add
    that same night twice. If a draft or issued invoice already exists, an
    explicitly labelled room-night line is added and invoice totals/balance
    are recalculated in the same transaction.
    """
    now_local = now_local or local_now()
    now_utc = now_local.astimezone(timezone.utc).replace(tzinfo=None)
    stays = db.scalars(
        select(Stay).where(
            Stay.status == "checked_in",
            or_(Stay.expected_checkout.is_not(None), Stay.check_out.is_not(None)),
        ).with_for_update()
    ).all()
    changed = 0
    for stay in stays:
        checkout = stay.expected_checkout or stay.check_out
        if checkout is None or checkout > now_utc:
            continue
        room = db.get(Room, stay.room_id)
        guest = db.get(Guest, stay.guest_id) if stay.guest_id else None
        if room is None or _is_demo_room(room) or (guest is not None and _is_demo_guest(guest)):
            continue
        invoice = None
        if stay.invoice_number:
            invoice = db.scalar(select(Invoice).options(selectinload(Invoice.items)).where(
                Invoice.invoice_number == stay.invoice_number, Invoice.status != "void",
            ).with_for_update())
        if invoice is None:
            invoice = db.scalar(select(Invoice).options(selectinload(Invoice.items)).where(
                Invoice.stay_id == stay.id, Invoice.status != "void",
            ).order_by(Invoice.id.desc()).limit(1).with_for_update())

        original_checkout = checkout
        nights_added = 0
        while checkout <= now_utc:
            checkout += timedelta(days=1)
            nights_added += 1

        if nights_added <= 0:
            continue
        stay.expected_checkout = checkout
        stay.nights = max(1, (_business_date(checkout) - _business_date(stay.check_in)).days)
        stay.updated_at = now_utc
        if invoice is not None:
            _sync_stay_invoice_extension(
                db, stay, room, invoice, original_checkout, checkout,
                label="Auto-extended stay", now_utc=now_utc,
            )
        conflicting_reservations = db.scalars(select(Reservation).where(
            Reservation.room_id == room.id,
            Reservation.status == "confirmed",
            Reservation.check_in < checkout,
            Reservation.check_out > now_utc,
        ).order_by(Reservation.check_in).limit(10)).all()
        conflict_note = (
            "; conflicts with confirmed reservation(s): "
            + ", ".join(str(item.id) for item in conflicting_reservations)
            if conflicting_reservations else ""
        )
        db.add(AuditLog(
            username="system", action="stay.auto_extend", entity="stay",
            entity_id=str(stay.id),
            detail=(f"room {room.number}; {nights_added} automatic night(s); "
                    f"new expected checkout {checkout.isoformat()}{conflict_note}"),
        ))
        changed += 1
    if changed:
        db.commit()
    return changed


def _room_invoice_balances(db: Session, *, exclude_drafts: bool = True) -> dict[int, Decimal]:
    """Expose a shared folio's outstanding balance on every room linked to it."""
    statement = (
        select(Invoice.id, Invoice.room_id, Invoice.invoice_number, Invoice.balance, Stay.room_id)
        .outerjoin(Stay, Stay.invoice_number == Invoice.invoice_number)
        .where(Invoice.balance > 0, Invoice.status.in_(("issued", "partial")))
    )
    if exclude_drafts:
        statement = statement.where(Invoice.is_draft.is_(False))
    room_ids_by_invoice: dict[int, set[int]] = {}
    balances_by_invoice: dict[int, Decimal] = {}
    for invoice_id, invoice_room_id, _number, balance, stay_room_id in db.execute(statement):
        room_ids = room_ids_by_invoice.setdefault(invoice_id, set())
        if invoice_room_id is not None:
            room_ids.add(invoice_room_id)
        if stay_room_id is not None:
            room_ids.add(stay_room_id)
        balances_by_invoice[invoice_id] = Decimal(str(balance or 0))
    result: dict[int, Decimal] = {}
    for invoice_id, room_ids in room_ids_by_invoice.items():
        for room_id in room_ids:
            result[room_id] = result.get(room_id, Decimal("0")) + balances_by_invoice[invoice_id]
    return result


def dashboard_data(db: Session, room_filter: str = "attention") -> dict:
    now_local = local_now()
    _auto_extend_overdue_stays(db, now_local)
    start, end = business_window(now_local.date())
    payment_ledger = db.scalars(
        select(models.Payment).options(selectinload(models.Payment.invoice)).where(
            models.Payment.paid_at >= start, models.Payment.paid_at < end,
            models.Payment.entry_type.in_(('payment', 'reversal')),
        )
    ).all()
    payment_ledger = [
        payment for payment in payment_ledger
        if payment.invoice is None or not payment.invoice.is_draft
    ]
    net = sum((Decimal(str(payment.amount or 0)) for payment in payment_ledger), Decimal('0'))
    # Dashboard income is the posted payment ledger, including negative
    # reversal entries, never an issued reservation or unpaid invoice total.
    gross = net
    cash = sum(
        (Decimal(str(payment.amount or 0)) for payment in payment_ledger
         if payment.method == "Cash"),
        Decimal('0'),
    )
    rooms = [room for room in db.scalars(
        select(Room).where(Room.active.is_(True)).order_by(Room.number)
    ).all() if not _is_demo_room(room)]
    active_stays = db.scalars(
        select(Stay).options(selectinload(Stay.guest)).where(Stay.status == "checked_in")
    ).all()
    stay_by_room = {
        stay.room_id: stay for stay in active_stays
        if not _is_demo_guest(stay.guest)
    }
    room_rows = []
    balances = _room_invoice_balances(db, exclude_drafts=True)
    today = now_local.date()
    for room in rooms:
        stay = stay_by_room.get(room.id)
        planned_checkout = (stay.expected_checkout or stay.check_out) if stay else None
        checkout_today = bool(planned_checkout and _business_date(planned_checkout) <= today)
        room_rows.append({
            "room": room, "stay": stay,
            "guest": stay.guest.name if stay else "",
            "checkout": (stay.expected_checkout or stay.check_out) if stay else None,
            "checkout_today": checkout_today,
            "balance": float(balances.get(room.id, 0) or 0),
        })
    if room_filter == "occupied":
        room_rows = [row for row in room_rows if row["room"].status == "occupied"]
    elif room_filter == "available":
        room_rows = [row for row in room_rows if row["room"].status == "available"]
    elif room_filter == "dirty":
        room_rows = [row for row in room_rows if row["room"].housekeeping_status == "dirty"]
    elif room_filter == "all":
        pass
    else:
        room_rows = [
            row for row in room_rows
            if row["room"].status == "occupied"
            or row["room"].housekeeping_status == "dirty"
            or row["checkout_today"]
        ]

    recent_candidates = db.scalars(
        select(Invoice).options(selectinload(Invoice.guest), selectinload(Invoice.room))
        .where(Invoice.status != "void", Invoice.is_draft.is_(False)).order_by(Invoice.issue_date.desc(), Invoice.id.desc())
        .limit(60)
    ).all()
    recent = [invoice for invoice in recent_candidates if not _is_demo_invoice(invoice)][:10]
    occupied = sum(room.status == "occupied" for room in rooms)
    capacity = len(rooms)
    rate = round(occupied / capacity * 100) if capacity else 0
    # Room revenue is the room-category share of posted collections, not the
    # entire payment on an invoice that happens to contain a room. This keeps
    # food/drink charges out of the room figure and includes partial receipts.
    category_income = income_service.build_income(
        db, now_local.date().isoformat(), now_local.date().isoformat(),
    )
    room_revenue = Decimal(str(category_income["by_category"].get("Room Revenue", 0)))
    yesterday_iso = (now_local.date() - timedelta(days=1)).isoformat()
    yesterday_income = income_service.build_income(db, yesterday_iso, yesterday_iso)
    yesterday_revenue = Decimal(str(yesterday_income.get("net_income", 0)))
    checkouts_today = sum(1 for row in room_rows if row["checkout_today"])
    available = sum(room.status == "available" for room in rooms)
    return {
        "business_date": now_local.strftime("%A, %d %B %Y"), "rooms": room_rows,
        "room_filter": room_filter, "gross": float(gross), "net": float(net),
        "recent": recent, "cash_today": float(cash),
        "invoice_count": len({payment.invoice_id for payment in payment_ledger if payment.invoice_id is not None}),
        "room_revenue": float(room_revenue), "yesterday_revenue": float(yesterday_revenue),
        "occupied": occupied, "capacity": capacity,
        "occupancy_rate": rate, "available": available,
        "checkouts_today": checkouts_today,
    }



# --- login throttling -------------------------------------------------------
# Per (client IP, username) sliding window. In-process only: with several
# workers each keeps its own counters, so a deployment with >1 worker should
# move this to the database or a shared cache.
LOGIN_MAX_FAILURES = max(1, int(os.getenv("ARATI_LOGIN_MAX_FAILURES", "5")))
LOGIN_WINDOW_SECONDS = max(30, int(os.getenv("ARATI_LOGIN_WINDOW_SECONDS", "900")))
_login_failures: dict[tuple[str, str], list[float]] = {}
_login_lock = threading.Lock()
# Paid once at import so a missing user costs the same PBKDF2 work as a real
# one: without it, response timing reveals which usernames exist.
_DUMMY_PASSWORD_HASH = auth.hash_password(secrets.token_hex(16))


def _login_identity(request: Request, username: str) -> tuple[str, str]:
    client = request.client.host if request.client else "unknown"
    return (client, username.strip().lower())


def _login_retry_after(key: tuple[str, str]) -> int:
    now = _time.monotonic()
    with _login_lock:
        attempts = [t for t in _login_failures.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        if attempts:
            _login_failures[key] = attempts
        else:
            _login_failures.pop(key, None)
        if len(attempts) < LOGIN_MAX_FAILURES:
            return 0
        return max(1, int(LOGIN_WINDOW_SECONDS - (now - attempts[0])) + 1)


def _record_login_failure(key: tuple[str, str]) -> None:
    now = _time.monotonic()
    with _login_lock:
        attempts = [t for t in _login_failures.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        attempts.append(now)
        _login_failures[key] = attempts


def _clear_login_failures(key: tuple[str, str]) -> None:
    with _login_lock:
        _login_failures.pop(key, None)


@app.get("/", include_in_schema=False)
def home(request: Request):
    return RedirectResponse("/dashboard" if request.session.get("user_id") else "/login", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db)):
    return render(request, "login.html", db)


@app.post("/login")
def login(
    request: Request, username: str = Form(""), password: str = Form(""),
    csrf_token: str = Form(""), db: Session = Depends(get_db),
):
    try:
        check_csrf(request, csrf_token)
    except HTTPException:
        return render(request, "login.html", db, {"error": "Your session or form expired. Please try again."}, 403)
    username = username.strip().lower()
    if not username or not password:
        return render(request, "login.html", db, {"error": "Please enter both username and password."}, 401)
    key = _login_identity(request, username)
    retry_after = _login_retry_after(key)
    if retry_after:
        return render(request, "login.html", db, {
            "error": "Too many failed sign-in attempts. Please wait a few minutes and try again.",
        }, 429, headers={"Retry-After": str(retry_after)})
    user = db.scalar(select(User).where(User.username == username, User.active.is_(True)))
    password_ok = auth.verify_password(
        password, user.password_hash if user is not None else _DUMMY_PASSWORD_HASH
    )
    if user is None or not password_ok:
        _record_login_failure(key)
        db.add(AuditLog(user_id=user.id if user is not None else None, username=username,
                        action="login.failed", entity="user",
                        entity_id=str(user.id) if user is not None else "",
                        detail=f"client={key[0]}"))
        db.commit()
        return render(request, "login.html", db, {"error": "Username or password is incorrect."}, 401)
    _clear_login_failures(key)
    request.session.clear()
    request.session["user_id"] = user.id
    request.session["sv"] = user.session_version or 0
    csrf(request)
    destination = "/password/change" if user.must_change_password else "/dashboard"
    return RedirectResponse(destination, status_code=303)


@app.get("/password/change", response_class=HTMLResponse)
def required_password_change_page(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if not user.must_change_password:
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "password_change.html", db)


@app.post("/password/change", response_class=HTMLResponse)
def required_password_change(
    request: Request, new_password: str = Form(""), confirm_password: str = Form(""),
    csrf_token: str = Form(""), db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if not user.must_change_password:
        return RedirectResponse("/dashboard", status_code=303)
    try:
        check_csrf(request, csrf_token)
    except HTTPException:
        return render(request, "password_change.html", db, {
            "error": "Your form expired. Refresh the page and try again.",
        }, status_code=403)
    if len(new_password) < 12:
        return render(request, "password_change.html", db, {
            "error": "Use a password with at least 12 characters.",
        }, status_code=422)
    if new_password != confirm_password:
        return render(request, "password_change.html", db, {
            "error": "The passwords do not match.",
        }, status_code=422)
    user.password_hash = auth.hash_password(new_password)
    user.must_change_password = False
    user.session_version = (user.session_version or 0) + 1
    db.commit()
    # Keep this browser signed in; every other cookie for this account is now stale.
    request.session["sv"] = user.session_version
    return RedirectResponse(toast_url("/dashboard", "Password updated.", "success"), status_code=303)


@app.post("/logout")
def logout(request: Request, csrf_token: str = Form("")):
    check_csrf(request, csrf_token)
    user_id = request.session.get("user_id")
    record_id = request.session.get("_session_record_id")
    if record_id and user_id:
        db = SessionLocal()
        try:
            row = db.get(UserSession, record_id)
            if row is not None and row.user_id == int(user_id) and row.revoked_at is None:
                row.revoked_at = models.utcnow()
                row.revoked_reason = "Signed out"
                db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, room_filter: str = Query("attention"),
              db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    return render(request, "dashboard.html", db, dashboard_data(db, room_filter))


@app.get("/dashboard/sales", response_class=HTMLResponse)
def dashboard_sales(request: Request, period: str = Query("30"),
                    db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    try:
        data = web_analytics.sales_details(db, period)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return render(request, "dashboard_sales.html", db, data)


@app.get("/dashboard/rooms", response_class=HTMLResponse)
def dashboard_rooms(request: Request, room_filter: str = Query("attention"),
                    db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    data = dashboard_data(db, room_filter)
    return render(request, "partials/room_rows.html", db, data)


ROOM_STATUS_PRIORITY = {"occupied": 0, "dirty": 1, "reserved": 2, "available": 3, "maintenance": 4}

ROOM_PHOTO_LIBRARY = {
    "standard room": (
        {"file": "standard-double-bed.jpg", "label": "Twin beds", "beds": ("double", "twin")},
    ),
    "family room": (
        {"file": "family-double-bed.jpg", "label": "Family room", "beds": ("double", "twin", "master", "single")},
    ),
    "deluxe room": (
        {"file": "deluxe-double-bed.jpg", "label": "Double bed", "beds": ("double", "twin")},
        {"file": "deluxe-king-size.jpg", "label": "King-size bed", "beds": ("king",)},
        {"file": "deluxe-single-bed.jpg", "label": "Single bed", "beds": ("single",)},
    ),
    "super deluxe room": (
        {"file": "super-deluxe-double-bed.jpg", "label": "Double bed", "beds": ("double", "twin")},
        {"file": "super-deluxe-king-size.jpg", "label": "King-size bed", "beds": ("king",)},
        {"file": "super-deluxe-interior.jpg", "label": "Room interior", "beds": ()},
    ),
    "suite deluxe room": (
        {"file": "suite-deluxe-king-size.jpg", "label": "Master bed", "beds": ("king", "master", "double")},
        {"file": "suite-deluxe-interior.jpg", "label": "Suite interior", "beds": ()},
    ),
    "king room": (
        {"file": "deluxe-king-size.jpg", "label": "King-size bed", "beds": ("king",)},
    ),
    "arati suite room": (
        {"file": "arati-suite-king-size.jpg", "label": "Suite king-size bed", "beds": ("king",)},
        {"file": "arati-suite-interior.jpg", "label": "Suite interior", "beds": ()},
    ),
}


def _room_photo_gallery(room: Room) -> list[dict]:
    raw_key = (room.type or "").strip()
    key = raw_key.casefold()
    aliases = {
        "super deluxe": "super deluxe room",
        "super-deluxe": "super deluxe room",
        "super deluxe room": "super deluxe room",
        "super deluxe rooms": "super deluxe room",
        "suite deluxe": "suite deluxe room",
        "suite-deluxe": "suite deluxe room",
        "suite deluxe room": "suite deluxe room",
        "suite deluxe rooms": "suite deluxe room",
        "suite": "arati suite room",
        "suite room": "arati suite room",
        "suite rooms": "arati suite room",
        "arati suite": "arati suite room",
        "arati suite room": "arati suite room",
        "arati suite rooms": "arati suite room",
        "deluxe": "deluxe room",
        "deluxe room": "deluxe room",
        "deluxe rooms": "deluxe room",
        "standard": "standard room",
        "standard room": "standard room",
        "standard rooms": "standard room",
        "family": "family room",
        "family room": "family room",
        "family rooms": "family room",
        "king room": "king room",
    }
    resolved_key = aliases.get(key, key)
    gallery = []
    for photo in ROOM_PHOTO_LIBRARY.get(resolved_key, ()):
        gallery.append({
            "path": f"/static/room-photos/{photo['file']}",
            "label": photo["label"],
            "alt": f"{room.type} - {photo['label']}",
            "beds": photo.get("beds", ()),
        })
    return gallery


def _room_primary_photo(room: Room, gallery: list[dict]) -> dict | None:
    bed = (room.bed_type or "").casefold()
    for photo in gallery:
        if any(tag in bed for tag in photo["beds"]):
            return photo
    return gallery[0] if gallery else None


def _filter_room_rows(rows: list[dict], filters: str = "attention", q: str = "") -> list[dict]:
    """Filter by status/search and put rooms that need attention first."""
    selected = {part.strip() for part in filters.split(",")}
    today = local_now().date()
    if "attention" in selected or "all" not in selected:
        if "attention" in selected:
            rows = [
                row for row in rows
                if row["status"] in {"occupied", "dirty"}
                or (row["stay"] and (row["stay"].expected_checkout or row["stay"].check_out)
                    and _business_date(row["stay"].expected_checkout or row["stay"].check_out) <= today)
            ]
        else:
            valid = selected & set(ROOM_STATUS_PRIORITY)
            if valid:
                rows = [row for row in rows if row["status"] in valid]
    if q.strip():
        term = q.strip().casefold()
        rows = [row for row in rows if term in row["room"].number.casefold()
                or term in row["room"].type.casefold()
                or (row["guest"] and term in row["guest"].name.casefold())]
    return sorted(rows, key=lambda row: (ROOM_STATUS_PRIORITY.get(row["status"], 9), row["room"].number))


@app.get("/rooms", response_class=HTMLResponse)
def rooms_page(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    _auto_extend_overdue_stays(db)
    data = _room_board_data(db)
    data["room_rows"] = _filter_room_rows(data["room_rows"], "all")
    data["view"] = "grid"
    return render(request, "rooms.html", db, data)


def _room_board_data(db: Session) -> dict:
    _auto_extend_overdue_stays(db)
    rooms = [room for room in db.scalars(
        select(Room).where(Room.active.is_(True)).order_by(Room.number)
    ).all() if not _is_demo_room(room)]
    stays = db.scalars(select(Stay).options(selectinload(Stay.guest)).where(Stay.status == "checked_in")).all()
    now = local_now()
    day_start, day_end = business_window(now.date())
    reservations = db.scalars(
        select(Reservation).options(selectinload(Reservation.guest))
        .where(Reservation.status == "confirmed")
        .order_by(Reservation.check_in)
    ).all()
    # Reservation and stay timestamps are stored as UTC-naive datetimes.
    # Compare them with UTC-naive now; local-naive comparisons hide bookings
    # that are still active later in the Kathmandu evening.
    now_utc_naive = now.astimezone(timezone.utc).replace(tzinfo=None)
    stay_by_room = {stay.room_id: stay for stay in stays}
    reservations_by_room = {}
    for reservation in reservations:
        reservations_by_room.setdefault(reservation.room_id, []).append(reservation)
    balances = _room_invoice_balances(db, exclude_drafts=True)
    rows = []
    for room in rooms:
        stay = stay_by_room.get(room.id)
        room_reservations = reservations_by_room.get(room.id, [])
        reservation = next(
            (item for item in room_reservations if item.check_out > now_utc_naive),
            None,
        )
        reservation_conflict = next((item for item in room_reservations if
            stay is not None
            and item.check_in < (stay.expected_checkout or stay.check_out or now_utc_naive)
            and item.check_out > now_utc_naive
        ), None)
        if room.housekeeping_status == "maintenance" or room.status == "maintenance":
            status = "maintenance"
        elif stay:
            status = "occupied"
        elif reservation and reservation.check_out > now_utc_naive:
            status = "reserved"
        elif room.housekeeping_status in {"dirty", "needs_cleaning"} or room.status == "dirty":
            status = "dirty"
        else:
            status = "available"
        
        # Calculate stay duration for occupied rooms
        stay_duration = None
        if stay and stay.check_in:
            check_in_local = stay.check_in.replace(tzinfo=timezone.utc).astimezone(BUSINESS_TZ)
            delta = now - check_in_local
            total_minutes = max(0, int(delta.total_seconds() // 60))
            days, remaining_minutes = divmod(total_minutes, 24 * 60)
            hours, minutes = divmod(remaining_minutes, 60)
            stay_duration = f"{days}d {hours}h {minutes}m"

        photos = _room_photo_gallery(room)
        floor_value = (room.floor or "").strip().casefold()
        block = "A" if floor_value in {"a", "1", "ground", "ground floor"} else "B"
        rows.append({
            "room": room, "block": block, "status": status, "stay": stay, "reservation": reservation,
            "reservation_conflict": reservation_conflict,
            "can_check_in": status == "available" or bool(
                status == "reserved" and reservation is not None
                and reservation.check_in <= now_utc_naive
            ),
            "guest": stay.guest if stay else reservation.guest if reservation else None,
            "balance": float(balances.get(room.id, 0) or 0),
            "stay_duration": stay_duration,
            "photos": photos, "photo": _room_primary_photo(room, photos),
        })
    counts = {name: sum(row["status"] == name for row in rows) for name in
              ("available", "occupied", "dirty", "reserved", "maintenance")}
    total = len(rows)
    percentages = {name: round(count / total * 100) if total else 0 for name, count in counts.items()}
    return {"room_rows": rows, "room_counts": counts, "room_percentages": percentages,
            "room_total": total, "business_date": local_now().strftime("%d %b %Y")}


@app.get("/rooms/board", response_class=HTMLResponse)
def room_board_partial(request: Request, filters: str = "all", q: str = "",
                       view: str = "grid", db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    rows = _filter_room_rows(_room_board_data(db)["room_rows"], filters, q)
    return render(request, "partials/room_board_content.html", db,
                   {"room_rows": rows, "view": view if view in {"grid", "list"} else "grid"})


@app.get("/rooms/board/summary", response_class=HTMLResponse)
def room_board_summary(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    return render(request, "partials/room_summary.html", db, _room_board_data(db))


def _room_action_response(message: str | None = None, kind: str = "success") -> Response:
    triggers = {"room-board-refresh": {}, "room-modal-close": {}}
    if message:
        triggers["showToast"] = toast_event(message, kind)
    return Response(status_code=204, headers={
        "HX-Trigger": json.dumps(triggers)
    })


@app.get("/future", response_class=HTMLResponse)
def future_page(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    today = local_now().date().isoformat()
    today_start_utc = datetime.combine(
        date.fromisoformat(today), time.min, BUSINESS_TZ_LOCAL,
    ).astimezone(timezone.utc).replace(tzinfo=None)
    reservations = db.scalars(
        select(Reservation).options(selectinload(Reservation.room), selectinload(Reservation.guest))
        .where(Reservation.status.in_(("confirmed", "checked_in")), Reservation.check_out >= today_start_utc)
        .order_by(Reservation.check_in, Reservation.id)
    ).all()
    payments = db.scalars(
        select(FuturePayment).options(
            selectinload(FuturePayment.reservation).selectinload(Reservation.room),
            selectinload(FuturePayment.reservation).selectinload(Reservation.guest),
            selectinload(FuturePayment.payment),
        ).where(FuturePayment.status.in_(("scheduled", "received")))
        .order_by(FuturePayment.due_date, FuturePayment.id)
    ).all()
    guest_ids = {row.reservation.guest_id for row in payments if row.reservation.guest_id}
    eligible_invoices_by_guest: dict[int, list[Invoice]] = {}
    if guest_ids:
        eligible_invoices = db.scalars(
            select(Invoice).options(selectinload(Invoice.room)).where(
                Invoice.guest_id.in_(guest_ids),
                Invoice.status.in_(("issued", "partial")),
                Invoice.is_draft.is_(False),
                Invoice.balance > 0,
            ).order_by(Invoice.issue_date.desc(), Invoice.id.desc())
        ).all()
        for invoice in eligible_invoices:
            if _is_demo_invoice(invoice):
                continue
            eligible_invoices_by_guest.setdefault(invoice.guest_id, []).append(invoice)
    return render(request, "future.html", db, {
        "reservations": reservations, "future_payments": payments, "today": today,
        "payment_methods": _payment_methods(db),
        "schedule_keys": {row.id: secrets.token_urlsafe(24) for row in reservations},
        "eligible_invoices_by_guest": eligible_invoices_by_guest,
    })


@app.post("/future/reservations/{reservation_id}/cancel")
async def future_reservation_cancel(request: Request, reservation_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    reservation = lock_reservation(db, reservation_id)
    if reservation is None:
        raise HTTPException(404, "Reservation not found.")
    if reservation.status != "confirmed":
        raise HTTPException(409, "Only confirmed future reservations can be cancelled here. Checked-in stays must be checked out separately.")
    reason = str(form.get("cancel_reason", "")).strip() or "Cancelled from Future Bookings & Payments"
    if len(reason) > 1000:
        raise HTTPException(422, "Cancellation reason must be 1,000 characters or fewer.")

    room = lock_room(db, reservation.room_id)
    transition_reservation(db, user, reservation, "cancelled", reason=reason)
    # Remove unpaid reminders while retaining any advances already received.
    db.execute(update(FuturePayment).where(
        FuturePayment.reservation_id == reservation.id,
        FuturePayment.status == "scheduled",
    ).values(status="cancelled"))
    if reservation.deposit > 0 and reservation.deposit_status != "forfeited":
        reservation.deposit_status = "forfeited"
        now = local_now()
        db.add(Refund(
            invoice_id=None, invoice_number="", kind="deposit_forfeiture", method="N/A",
            amount=reservation.deposit, reason=f"Deposit forfeited: {reason}",
            refunded_at=now.astimezone(timezone.utc).replace(tzinfo=None),
            business_date=now.date().isoformat(), user_id=user.id,
            created_at=now.astimezone(timezone.utc).replace(tzinfo=None),
        ))
    if room is not None and room.status == "reserved":
        remaining_reservation = db.scalar(select(Reservation.id).where(
            Reservation.room_id == room.id,
            Reservation.status == "confirmed",
            Reservation.id != reservation.id,
        ).limit(1))
        if remaining_reservation is None:
            room.status = "available"
    _audit(db, user, "reservation.cancel", "reservation", str(reservation.id),
           f"{reservation.guest_name} · cancelled from future bookings · {reason}")
    db.commit()
    return RedirectResponse(toast_url("/future", "Future reservation cancelled. Unpaid scheduled payments were cancelled; received advances remain recorded.", "warning"), status_code=303)


@app.post("/future/payments")
async def future_payment_create(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    try:
        reservation_id = int(str(form.get("reservation_id", "")))
        reservation = db.scalar(select(Reservation).where(Reservation.id == reservation_id).with_for_update())
        if reservation is None or reservation.status not in {"confirmed", "checked_in"}:
            raise ValueError("Choose an active confirmed or checked-in reservation.")
        due_date = date.fromisoformat(str(form.get("due_date", ""))).isoformat()
        if due_date < local_now().date().isoformat():
            raise ValueError("A scheduled payment date cannot be in the past.")
        amount = Decimal(str(form.get("amount", ""))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if not amount.is_finite() or amount <= 0 or amount > Decimal("9999999999.99"):
            raise ValueError("Enter a valid payment amount greater than zero.")
        note = str(form.get("note", "")).strip()
        if len(note) > 500:
            raise ValueError("Payment note must be 500 characters or fewer.")
        key = str(form.get("idempotency_key", "")).strip()[:100] or secrets.token_urlsafe(32)
        existing = db.scalar(select(FuturePayment).where(FuturePayment.idempotency_key == key))
        if existing:
            return RedirectResponse(toast_url("/future", "This scheduled payment was already saved.", "info"), status_code=303)
        db.add(FuturePayment(
            reservation_id=reservation.id, amount=amount, due_date=due_date,
            status="scheduled", note=note, idempotency_key=key,
            created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None), user_id=user.id,
        ))
        _audit(db, user, "future_payment.schedule", "reservation", str(reservation.id), f"NPR {amount:.2f} due {due_date}")
        db.commit()
        return RedirectResponse(toast_url("/future", "Future payment scheduled.", "success"), status_code=303)
    except (ValueError, InvalidOperation) as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc


@app.post("/future/payments/{future_payment_id}/receive")
async def future_payment_receive(request: Request, future_payment_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    future_payment = db.scalar(select(FuturePayment).where(FuturePayment.id == future_payment_id).with_for_update())
    if future_payment is None:
        raise HTTPException(404, "Scheduled payment not found.")
    if future_payment.status == "received" and future_payment.payment_id:
        return RedirectResponse(toast_url("/future", "This advance was already recorded.", "info"), status_code=303)
    if future_payment.status != "scheduled":
        raise HTTPException(409, "Only scheduled payments can be marked received.")
    method = str(form.get("method", "Cash")).strip()
    if method not in _payment_methods(db):
        raise HTTPException(422, "Choose a valid payment method.")
    now = local_now()
    payment = Payment(
        amount=future_payment.amount, method=method, paid_at=now.astimezone(timezone.utc).replace(tzinfo=None),
        received_by=user.username, invoice_number=f"RES-{future_payment.reservation_id}",
        business_date=now.date().isoformat(), user_id=user.id, entry_type="advance",
        idempotency_key=f"future-payment-{future_payment.id}",
        note=f"Reservation advance · {future_payment.note}".strip(),
    )
    db.add(payment)
    db.flush()
    future_payment.payment_id = payment.id
    future_payment.status = "received"
    future_payment.method = method
    future_payment.received_at = now.astimezone(timezone.utc).replace(tzinfo=None)
    _audit(db, user, "future_payment.receive", "reservation", str(future_payment.reservation_id), f"NPR {future_payment.amount:.2f} received as unapplied advance")
    db.commit()
    return RedirectResponse(toast_url("/future", "Advance recorded in the payment ledger. It remains unapplied until linked to a receipt.", "success"), status_code=303)


@app.post("/future/payments/{future_payment_id}/allocate")
async def future_payment_allocate(request: Request, future_payment_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))

    future_payment = db.scalar(
        select(FuturePayment).where(FuturePayment.id == future_payment_id).with_for_update()
    )
    if future_payment is None:
        raise HTTPException(404, "Reservation advance not found.")
    if future_payment.status != "received" or future_payment.payment_id is None:
        raise HTTPException(409, "Only an advance that has actually been received can be allocated.")

    payment = db.scalar(
        select(Payment).where(Payment.id == future_payment.payment_id).with_for_update()
    )
    reservation = db.get(Reservation, future_payment.reservation_id)
    if payment is None or reservation is None:
        raise HTTPException(409, "The reservation advance ledger link is incomplete.")
    if payment.entry_type != "advance" or payment.invoice_id is not None:
        raise HTTPException(409, "This advance has already been allocated or otherwise linked.")

    try:
        invoice_id = int(str(form.get("invoice_id", "")).strip())
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, "Choose an issued receipt for this guest.") from exc
    invoice = db.scalar(select(Invoice).where(Invoice.id == invoice_id).with_for_update())
    if invoice is None:
        raise HTTPException(404, "Receipt not found.")
    if invoice.guest_id != reservation.guest_id:
        raise HTTPException(422, "An advance can only be allocated to a receipt belonging to the same guest.")
    if invoice.status not in {"issued", "partial"} or invoice.is_draft or _is_demo_invoice(invoice):
        raise HTTPException(409, "Choose a genuine issued receipt that is still open for payment.")

    amount = Decimal(str(payment.amount or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    scheduled_amount = Decimal(str(future_payment.amount or 0)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP,
    )
    outstanding = Decimal(str(invoice.balance or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if not amount.is_finite() or amount <= 0 or amount != scheduled_amount:
        raise HTTPException(409, "The recorded advance amount does not match its reservation payment entry.")
    if outstanding <= 0:
        raise HTTPException(409, "This receipt has no outstanding balance.")
    if amount > outstanding:
        raise HTTPException(
            422,
            f"The advance ({money(amount)}) is greater than this receipt's outstanding balance ({money(outstanding)}). Choose a receipt with enough balance.",
        )

    # Reclassify the original cash receipt; do not create a second cash entry.
    # Conditional updates make allocation one-time even when two staff submit
    # the same advance at nearly the same moment.
    payment_note = (
        f"{payment.note or 'Reservation advance'} · allocated to receipt {invoice.invoice_number}"
    )[:2000]
    payment_update = db.execute(
        update(Payment).where(
            Payment.id == payment.id,
            Payment.entry_type == "advance",
            Payment.invoice_id.is_(None),
        ).values(
            invoice_id=invoice.id,
            invoice_number=invoice.invoice_number,
            entry_type="payment",
            note=payment_note,
        ).execution_options(synchronize_session=False)
    )
    if payment_update.rowcount != 1:
        db.rollback()
        raise HTTPException(409, "This advance has already been allocated. Refresh the Future Payments page.")

    invoice_update = db.execute(
        update(Invoice).where(
            Invoice.id == invoice.id,
            Invoice.status.in_(("issued", "partial")),
            Invoice.is_draft.is_(False),
            Invoice.balance >= amount,
        ).values(
            paid_amount=Invoice.paid_amount + amount,
            balance=Invoice.balance - amount,
            status=case((Invoice.balance == amount, "paid"), else_="partial"),
        ).execution_options(synchronize_session=False)
    )
    if invoice_update.rowcount != 1:
        db.rollback()
        raise HTTPException(409, "The receipt balance changed before allocation. Refresh and try again.")

    db.refresh(payment)
    db.refresh(invoice)
    if invoice.balance == 0 and invoice.stay is not None and invoice.stay.status == "checked_out":
        invoice.stay.room.status = "dirty"
        invoice.stay.room.housekeeping_status = "dirty"

    _audit(
        db, user, "future_payment.allocate", "payment", str(payment.id),
        f"Reservation {reservation.id} advance NPR {amount:.2f} allocated to receipt {invoice.invoice_number}; no new cash entry created",
    )
    db.commit()
    return RedirectResponse(
        toast_url("/future", f"{money(amount)} advance allocated to receipt {invoice.invoice_number}.", "success"),
        status_code=303,
    )


@app.post("/future/payments/{future_payment_id}/cancel")
async def future_payment_cancel(request: Request, future_payment_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    future_payment = db.scalar(select(FuturePayment).where(FuturePayment.id == future_payment_id).with_for_update())
    if future_payment is None:
        raise HTTPException(404, "Scheduled payment not found.")
    if future_payment.status != "scheduled":
        raise HTTPException(409, "Only unpaid scheduled amounts can be cancelled. Received advances require a separate refund/reversal.")
    future_payment.status = "cancelled"
    _audit(db, user, "future_payment.cancel", "reservation", str(future_payment.reservation_id), f"NPR {future_payment.amount:.2f} scheduled payment cancelled")
    db.commit()
    return RedirectResponse(toast_url("/future", "Scheduled payment cancelled.", "success"), status_code=303)


def _room_action_result(request: Request, message: str | None = None, kind: str = "success"):
    """Return an HTMX event or a browser redirect for progressive enhancement."""
    if request.headers.get("HX-Request", "").lower() == "true":
        return _room_action_response(message, kind)
    return RedirectResponse(
        toast_url("/rooms", message or "Room updated.", kind), status_code=303,
    )


def _guest_from_form(db: Session, value: str) -> Guest | None:
    if not value.strip():
        return None
    try:
        return db.get(Guest, int(value))
    except ValueError as exc:
        raise HTTPException(422, "Select a valid guest.") from exc


def _parse_local_datetime(value: str, field_name: str) -> datetime:
    try:
        return datetime.fromisoformat(value).replace(tzinfo=BUSINESS_TZ).astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError as exc:
        raise HTTPException(422, f"Enter a valid {field_name} date and time.") from exc


def _business_date(value: datetime):
    return value.replace(tzinfo=timezone.utc).astimezone(BUSINESS_TZ).date()


def _audit(db: Session, user: User, action: str, entity: str, entity_id: str, detail: str) -> None:
    db.add(AuditLog(
        user_id=user.id, username=user.username, action=action,
        entity=entity, entity_id=entity_id, detail=detail,
    ))


def _reverse_invoice_payments(db: Session, user: User, invoice: Invoice, reason: str) -> None:
    """Reverse only cash still retained after refunds; refund rows remain intact."""
    original_payments = db.scalars(select(Payment).where(
        Payment.invoice_id == invoice.id, Payment.entry_type == "payment",
    ).order_by(Payment.id)).all()
    refunded = db.scalar(select(func.coalesce(func.sum(Refund.amount), 0)).where(
        Refund.invoice_id == invoice.id, Refund.kind == "refund",
    )) or Decimal("0")
    refund_remaining = max(Decimal("0"), Decimal(str(refunded)))
    reversed_total = Decimal("0")
    now = local_now()
    for payment in original_payments:
        already_reversed = db.scalar(select(Payment.id).where(
            Payment.reversal_of_id == payment.id, Payment.entry_type == "reversal",
        ))
        if already_reversed:
            continue
        gross = max(Decimal("0"), Decimal(str(payment.amount)))
        refund_share = min(gross, refund_remaining)
        refund_remaining -= refund_share
        retained = gross - refund_share
        reversed_total += retained
        # Keep a zero-value reversal marker when a payment was fully refunded so
        # retries cannot later reverse that original cash receipt a second time.
        db.add(Payment(
            invoice_id=invoice.id,
            amount=-retained,
            method=payment.method,
            paid_at=now.astimezone(timezone.utc).replace(tzinfo=None),
            received_by=user.username,
            note=f"Reversal: {reason}",
            invoice_number=payment.invoice_number,
            business_date=now.date().isoformat(),
            user_id=user.id,
            entry_type="reversal",
            idempotency_key=f"reversal:payment:{payment.id}:{reason[:20]}",
            reversal_of_id=payment.id,
        ))
    if reversed_total:
        invoice.paid_amount = max(
            Decimal("0"), Decimal(str(invoice.paid_amount)) - reversed_total,
        )
        invoice.balance = Decimal(str(invoice.total)) - Decimal(str(invoice.paid_amount))
        invoice.status = (
            "paid" if invoice.balance <= 0
            else "partial" if invoice.paid_amount > 0
            else "issued"
        )


MAX_MONEY_INPUT = Decimal("100000000")  # 10 crore ceiling per field
MAX_QUANTITY_INPUT = Decimal("10000")


def _finite(value: Decimal, label: str) -> Decimal:
    """Reject NaN/Infinity before any comparison or arithmetic touches it."""
    if not value.is_finite():
        raise ValueError(f"{label} must be a finite number.")
    return value


def _bounded_money(value: Decimal, label: str, maximum: Decimal = MAX_MONEY_INPUT) -> Decimal:
    _finite(value, label)
    if value < 0 or value > maximum:
        raise ValueError(f"{label} must be between 0 and {maximum}.")
    return value


def _draft_access(
    invoice: Invoice, user: User, *, db: Session | None = None,
    room_ids: list[int] | None = None,
) -> None:
    """Restrict private drafts, but let staff share a multi-room group folio."""
    if invoice.user_id is None or invoice.user_id == user.id or user.role == "admin":
        return

    # A multi-room reservation is one guest folio shared across its rooms.
    # Staff working at any room in that same booking group must be able to
    # reopen/update the common draft, even if another staff member created it.
    if db is not None and invoice.stay_id is not None:
        anchor_stay = db.get(Stay, invoice.stay_id)
        reservation = (
            db.get(Reservation, anchor_stay.reservation_id)
            if anchor_stay is not None and anchor_stay.reservation_id else None
        )
        group_id = reservation.booking_group_id if reservation is not None else None
        if group_id and anchor_stay is not None and anchor_stay.guest_id == invoice.guest_id:
            group_room_ids = set(db.scalars(select(Reservation.room_id).where(
                Reservation.booking_group_id == group_id,
            )).all())
            requested_room_ids = {int(value) for value in (room_ids or []) if int(value) > 0}
            if (
                len(group_room_ids) > 1
                and invoice.room_id in group_room_ids
                and (not requested_room_ids or requested_room_ids.issubset(group_room_ids))
            ):
                return

    raise HTTPException(403, "This draft receipt belongs to another staff account.")


def _stay_has_shared_billing(db: Session, stay: Stay) -> bool:
    """Detect sibling stays whose charges would be damaged by undoing one check-in."""
    if stay.invoice_number:
        sibling_invoice_stay = db.scalar(select(Stay.id).where(
            Stay.id != stay.id,
            Stay.invoice_number == stay.invoice_number,
        ).limit(1))
        if sibling_invoice_stay is not None:
            return True

    if stay.reservation_id:
        reservation = db.get(Reservation, stay.reservation_id)
        if reservation and reservation.booking_group_id:
            sibling_group_stay = db.scalar(
                select(Stay.id)
                .join(Reservation, Stay.reservation_id == Reservation.id)
                .where(
                    Stay.id != stay.id,
                    Stay.status == "checked_in",
                    Reservation.booking_group_id == reservation.booking_group_id,
                ).limit(1)
            )
            if sibling_group_stay is not None:
                return True

    draft = db.scalar(select(Invoice).where(
        Invoice.stay_id == stay.id,
        Invoice.status == "draft",
    ))
    if draft is not None:
        room_labels = set(db.scalars(select(InvoiceItem.description).where(
            InvoiceItem.invoice_id == draft.id,
            InvoiceItem.category == "room",
        )).all())
        if room_labels:
            siblings = db.scalars(select(Stay).where(
                Stay.id != stay.id,
                Stay.status == "checked_in",
            )).all()
            for sibling in siblings:
                sibling_room = db.get(Room, sibling.room_id)
                if sibling_room and f"Room {sibling_room.number} - {sibling_room.type}" in room_labels:
                    return True
    return False


def _stay_folio(db: Session, stay: Stay) -> dict:
    room = db.get(Room, stay.room_id)
    if room is None:
        raise HTTPException(404, "The stay's room no longer exists.")
    room_label = room.number
    nightly_rate = stay.nightly_rate or room.nightly_rate
    charges = db.scalars(
        select(RoomCharge).where(RoomCharge.stay_id == stay.id)
        .order_by(RoomCharge.charge_date, RoomCharge.id)
    ).all()
    departure = stay.expected_checkout or stay.check_out
    nights = 1
    if departure:
        nights = max(1, (_business_date(departure) - _business_date(stay.check_in)).days)
    nights += sum(
        1 for charge in charges
        if charge.category == "room" and charge.description.startswith("Extra night")
    )
    lines = [Line(
        description=f"Room {room_label} — {nights} night(s)",
        qty=float(nights), unit_price=float(nightly_rate),
        category="room",
    )]
    lines.extend(Line(
        description=charge.description,
        qty=float(charge.quantity),
        unit_price=float(charge.unit_price),
        category=charge.category,
    ) for charge in charges)
    settings = _billing_settings(db)
    try:
        service_charge_rate = float(settings.get("service_charge_rate", "10"))
        vat_rate = float(settings.get("vat_rate", "13"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(500, "Hotel billing rates are invalid. Update Hotel Settings.") from exc
    totals = compute_totals(
        lines, service_charge_rate=service_charge_rate,
        vat_rate=vat_rate, bill_type="tax",
    )
    return {"room": room, "charges": charges, "lines": lines, "nights": nights, "totals": totals}


@app.get("/rooms/{room_id}/billing")
def room_billing_target(request: Request, room_id: int, db: Session = Depends(get_db)):
    """Open the billing workspace for this room, never the receipt detail page."""
    user_or_redirect(request, db)
    room = db.get(Room, room_id)
    if room is None:
        raise HTTPException(404, "Room not found.")
    return RedirectResponse(f"/billing/create?room_id={room_id}", status_code=303)

@app.get("/rooms/{room_id}/checkin", response_class=HTMLResponse)
def room_checkin_modal(request: Request, room_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    room = lock_room(db, room_id)
    room_row = next(
        (row for row in _room_board_data(db)["room_rows"] if row["room"].id == room_id), None
    )
    if not room or not room_row or room_row["status"] not in {"available", "reserved"}:
        raise HTTPException(409, "This room cannot be checked in right now.")
    if room_row["status"] == "reserved" and not room_row.get("can_check_in"):
        booking = room_row.get("reservation")
        arrival = local_datetime(booking.check_in, "%d %b %Y at %H:%M") if booking else "the scheduled arrival"
        raise HTTPException(409, f"This room is reserved for {arrival}. Check-in is not available before the reservation starts.")
    start, end = business_window(local_now().date())
    reservation = db.scalar(select(Reservation).options(selectinload(Reservation.guest)).where(
        Reservation.room_id == room.id, Reservation.status == "confirmed",
        Reservation.check_in < end, Reservation.check_out > start,
    ).order_by(Reservation.check_in).with_for_update())
    return render(request, "partials/room_checkin_modal.html", db, {
        "room": room, "reservation": reservation,
        "guests": db.scalars(select(Guest).order_by(Guest.name)).all(),
        "now_local": local_now().strftime("%Y-%m-%dT%H:%M"),
        "checkout_local": (
            local_datetime(reservation.check_out, "%Y-%m-%dT%H:%M") if reservation
            else datetime.combine(local_now().date() + timedelta(days=1), time(11, 0), BUSINESS_TZ).strftime("%Y-%m-%dT%H:%M")
        ),
        "guest_name_val": (
            reservation.guest_name or (reservation.guest.name if reservation.guest else "")
            if reservation else ""
        ),
        "phone_val": (
            reservation.guest_phone or (reservation.guest.phone if reservation.guest else "")
            if reservation else ""
        ),
        "email_val": (
            reservation.guest_email or (reservation.guest.email if reservation.guest else "")
            if reservation else ""
        ),
        "address_val": (
            reservation.guest_address or (reservation.guest.address if reservation.guest else "")
            if reservation else ""
        ),
    })


@app.post("/rooms/{room_id}/checkin")
async def room_checkin(request: Request, room_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    room = lock_room(db, room_id)
    if not room:
        raise HTTPException(404, "Room not found.")

    start, end = business_window(local_now().date())
    reservation = db.scalar(select(Reservation).options(selectinload(Reservation.guest)).where(
        Reservation.room_id == room.id, Reservation.status == "confirmed",
        Reservation.check_in < end, Reservation.check_out > start,
    ).order_by(Reservation.check_in).with_for_update())
    guests = db.scalars(select(Guest).order_by(Guest.name)).all()

    try:
        check_csrf(request, str(form.get("csrf_token", "")))
        room_row = next(
            (row for row in _room_board_data(db)["room_rows"] if row["room"].id == room_id), None
        )
        if not room_row or room_row["status"] not in {"available", "reserved"}:
            raise ValueError("This room cannot be checked in right now (it may need cleaning or already be occupied).")
        if room_row["status"] == "reserved" and not room_row.get("can_check_in"):
            booking = room_row.get("reservation")
            arrival = local_datetime(booking.check_in, "%d %b %Y at %H:%M") if booking else "the scheduled arrival"
            raise ValueError(f"This room is reserved for {arrival}. Early check-in is blocked.")

        guest_id = str(form.get("guest_id", "")).strip()
        guest = _guest_from_form(db, guest_id)
        if reservation and guest and reservation.guest_id and guest.id != reservation.guest_id:
            raise ValueError(f"Room {room.number} is reserved for {reservation.guest.name}.")
        if reservation and guest is None:
            guest = reservation.guest

        guest_name = str(form.get("guest_name", "")).strip()
        guest_phone = str(form.get("phone", "")).strip()
        guest_email = str(form.get("email", "")).strip()[:180]
        guest_address = str(form.get("address", "")).strip()
        guest_pan = str(form.get("pan_vat", "")).strip() or str(form.get("guest_pan", "")).strip()
        guest_citizenship = str(form.get("citizenship_no", "")).strip()
        if not guest_name and reservation:
            guest_name = reservation.guest_name or (guest.name if guest else "")
        if not guest_phone and reservation:
            guest_phone = reservation.guest_phone or (guest.phone if guest else "")
        if not guest_email and reservation:
            guest_email = reservation.guest_email or (guest.email if guest else "")
        if not guest_address and reservation:
            guest_address = reservation.guest_address or (guest.address if guest else "")
        if not guest_pan and reservation:
            guest_pan = reservation.guest_pan

        if not guest_name and not guest:
            raise ValueError("Enter a guest name for check-in.")

        guest = guest_service.get_or_create_guest(
            db,
            name=guest_name or (guest.full_name if guest else "") or (guest.name if guest else ""),
            phone=guest_phone or (guest.phone if guest else ""),
            email=guest_email or (guest.email if guest else ""),
            address=guest_address or (guest.address if guest else ""),
            pan_vat=guest_pan or (getattr(guest, "pan_vat_number", "") if guest else ""),
            id_type="Citizenship" if guest_citizenship else (guest.id_type if guest else ""),
            id_number=guest_citizenship or (guest.id_number if guest else ""),
            customer_type=(guest.customer_type if guest else "individual") or "individual",
        )

        check_in = _parse_local_datetime(str(form.get("check_in", "")), "check-in")
        checkout_raw = str(form.get("check_out", "")).strip()
        check_out = _parse_local_datetime(checkout_raw, "check-out") if checkout_raw else None
        if reservation and not (reservation.check_in <= check_in < reservation.check_out):
            raise ValueError("Check-in must fall within the reservation dates.")
        if check_out is None:
            check_out = reservation.check_out if reservation else check_in + timedelta(days=1)
        if check_out <= check_in:
            raise ValueError("Check-out date and time must be after check-in.")
        conflicting_reservation = db.scalar(select(Reservation.id).where(
            Reservation.room_id == room.id,
            Reservation.status == "confirmed",
            Reservation.check_in < check_out,
            Reservation.check_out > check_in,
            Reservation.id != (reservation.id if reservation else -1),
        ).limit(1))
        if conflicting_reservation is not None:
            raise ValueError("The requested stay overlaps another confirmed reservation.")
        if reservation:
            reservation.pre_checkin_room_status = room.status
            reservation.pre_checkin_housekeeping_status = room.housekeeping_status
            transition_reservation(db, user, reservation, "checked_in", reason="Guest checked in")

        rate_raw = room.nightly_rate
        if reservation and reservation.nightly_rate > 0:
            rate_raw = reservation.nightly_rate
        try:
            nightly_rate = Decimal(str(rate_raw or 0))
        except Exception:
            nightly_rate = room.nightly_rate or Decimal("0")

        stay = Stay(
            room_id=room.id,
            guest_id=guest.id,
            reservation_id=reservation.id if reservation else None,
            check_in=check_in,
            check_out=None,
            expected_checkout=check_out,
            nights=(
                max(1, (_business_date(check_out) - _business_date(check_in)).days)
                if check_out else 1
            ),
            nightly_rate=nightly_rate,
            rate_per_night=nightly_rate,
            room_number=room.number,
            guest_name=guest.full_name or guest.name,
            guest_phone=guest.phone or "",
            guest_email=guest.email or "",
            guest_address=guest.address or "",
            guest_pan=guest.pan_vat_number or guest_pan or "",
            business_date=_business_date(check_in).isoformat(),
            created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None),
            updated_at=local_now().astimezone(timezone.utc).replace(tzinfo=None),
            user_id=user.id,
            status="checked_in",
        )
        db.add(stay)
        db.flush()

        room.status = "occupied"
        room.housekeeping_status = "clean"

        db.commit()
        return _room_action_result(request, f'Room {room.number} checked in to {(guest.full_name or guest.name)}.')
    except HTTPException as exc:
        db.rollback()
        if exc.status_code != 422:
            raise
        error_msg = exc.detail
        return render(request, "partials/room_checkin_modal.html", db, {
            "room": room, "reservation": reservation, "guests": guests,
            "now_local": str(form.get("check_in", "")) or local_now().strftime("%Y-%m-%dT%H:%M"),
            "checkout_local": str(form.get("check_out", "")),
            "error": error_msg,
            "guest_name_val": str(form.get("guest_name", "")),
            "phone_val": str(form.get("phone", "")),
            "email_val": str(form.get("email", "")),
            "address_val": str(form.get("address", "")),
            "citizenship_no_val": str(form.get("citizenship_no", "")),
            "selected_guest_id": str(form.get("guest_id", "")),
        }, status_code=200)
    except ValueError as exc:
        db.rollback()
        error_msg = str(exc)
        return render(request, "partials/room_checkin_modal.html", db, {
            "room": room, "reservation": reservation, "guests": guests,
            "now_local": str(form.get("check_in", "")) or local_now().strftime("%Y-%m-%dT%H:%M"),
            "checkout_local": str(form.get("check_out", "")),
            "error": error_msg,
            "guest_name_val": str(form.get("guest_name", "")),
            "phone_val": str(form.get("phone", "")),
            "email_val": str(form.get("email", "")),
            "address_val": str(form.get("address", "")),
            "citizenship_no_val": str(form.get("citizenship_no", "")),
            "selected_guest_id": str(form.get("guest_id", "")),
        }, status_code=200)


def _get_guest_active_stays(db: Session, guest_id: int) -> list[Stay]:
    """Get all checked-in stays for a guest, ordered by check_in (first room first)."""
    return db.scalars(
        select(Stay).where(
            Stay.guest_id == guest_id, Stay.status == "checked_in"
        ).order_by(Stay.check_in)
    ).all()


def _combine_guest_folios(db: Session, stays: list[Stay]) -> dict:
    """Combine multiple stays for the same guest into a single folio."""
    if not stays:
        return {"room": None, "charges": [], "lines": [], "nights": 0, "totals": None, "stays": []}
    
    all_charges = []
    all_lines = []
    total_nights = 0
    first_stay = stays[0]
    first_room = db.get(Room, first_stay.room_id)
    
    # Collect all charges from all stays
    for stay in stays:
        room = db.get(Room, stay.room_id)
        room_label = room.number if room is not None else (stay.room_number or f"Room {stay.room_id}")
        nightly_rate = stay.nightly_rate or (room.nightly_rate if room is not None else Decimal("0"))
        charges = db.scalars(
            select(RoomCharge).where(RoomCharge.stay_id == stay.id)
            .order_by(RoomCharge.charge_date, RoomCharge.id)
        ).all()
        all_charges.extend(charges)
        
        departure = stay.expected_checkout or stay.check_out
        nights = 1
        if departure:
            nights = max(1, (_business_date(departure) - _business_date(stay.check_in)).days)
        nights += sum(
            1 for charge in charges
            if charge.category == "room" and charge.description.startswith("Extra night")
        )
        total_nights += nights
        
        # Room line for this stay
        all_lines.append(Line(
            description=f"Room {room_label} — {nights} night(s)",
            qty=float(nights),
            unit_price=float(nightly_rate),
            category="room",
        ))
        
        # Additional charges for this stay
        for charge in charges:
            all_lines.append(Line(
                description=charge.description,
                qty=float(charge.quantity),
                unit_price=float(charge.unit_price),
                category=charge.category,
            ))
    
    settings = _billing_settings(db)
    try:
        service_charge_rate = float(settings.get("service_charge_rate", "10"))
        vat_rate = float(settings.get("vat_rate", "13"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(500, "Hotel billing rates are invalid. Update Hotel Settings.") from exc
    
    totals = compute_totals(
        all_lines, service_charge_rate=service_charge_rate,
        vat_rate=vat_rate, bill_type="tax",
    )
    
    return {
        "room": first_room,
        "charges": all_charges,
        "lines": all_lines,
        "nights": total_nights,
        "totals": totals,
        "stays": stays,
    }


def _checkout_guest_name(stay: Stay, db: Session) -> str:
    """Return a normalized display name for matching duplicate guest records."""
    guest = db.get(Guest, stay.guest_id) if stay.guest_id else None
    raw_name = stay.guest_name or ((guest.full_name or guest.name) if guest else "")
    return " ".join((raw_name or "").split()).casefold()


def _related_checkout_stays(db: Session, stay: Stay, invoice: Invoice | None) -> list[Stay]:
    """Find checked-in sibling rooms on this exact invoice and guest identity."""
    if invoice is None or not stay.invoice_number:
        return []
    candidates = db.scalars(
        select(Stay).options(selectinload(Stay.room)).where(
            Stay.status == "checked_in",
            Stay.invoice_number == stay.invoice_number,
            Stay.id != stay.id,
        ).order_by(Stay.room_number, Stay.id)
    ).all()
    current_name = _checkout_guest_name(stay, db)
    return [
        candidate for candidate in candidates
        if candidate.guest_id == stay.guest_id
        or (current_name and _checkout_guest_name(candidate, db) == current_name)
    ]


@app.get("/rooms/{room_id}/checkout", response_class=HTMLResponse)
def room_checkout_modal(request: Request, room_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    row = next((row for row in _room_board_data(db)["room_rows"] if row["room"].id == room_id), None)
    if not row or not row["stay"]:
        raise HTTPException(404, "No active stay found for this room.")
    
    stay = row["stay"]
    
    invoiced = db.scalar(
        select(Invoice).where(
            Invoice.invoice_number == stay.invoice_number,
            Invoice.status != "void",
        )
    ) if stay.invoice_number else None
    
    related_checkout_stays = _related_checkout_stays(db, stay, invoiced)
    return render(request, "partials/room_checkout_modal.html", db, {
        "row": row,
        "payment_methods": _payment_methods(db),
        "invoiced_invoice": invoiced,
        "checkout_stay_id": stay.id,
        "related_checkout_stays": related_checkout_stays,
    })


@app.post("/rooms/{room_id}/checkout")
def room_checkout(
    request: Request, room_id: int, csrf_token: str = Form(""),
    amount_paid: str = Form("0"), payment_method: str = Form(""),
    stay_id: int = Form(0), also_checkout_stay_ids: list[int] = Form([]),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    invoiced_invoice = None
    try:
        check_csrf(request, csrf_token)
        room = lock_room(db, room_id)
        stay = db.scalar(select(Stay).where(Stay.room_id == room_id, Stay.status == "checked_in").with_for_update())
        if room is None:
            raise ValueError("Room not found.")
        requested_stay = db.get(Stay, stay_id) if stay_id else None
        if requested_stay is not None and requested_stay.room_id == room_id:
            if requested_stay.status == "checked_out" and requested_stay.checkout_key:
                completed = db.scalar(select(Invoice).where(
                    Invoice.invoice_number == requested_stay.invoice_number,
                ))
                if completed is not None:
                    return _room_action_result(request,
                        f"Room {room.number} was already checked out; receipt {completed.invoice_number} was kept.",
                        "info",
                    )
            if stay is not None and stay.id != requested_stay.id:
                raise ValueError("This checkout form belongs to a previous stay. Refresh the room before continuing.")
        if stay is None:
            completed_stay = requested_stay if (
                requested_stay is not None and requested_stay.room_id == room_id
                and requested_stay.status == "checked_out" and requested_stay.checkout_key
            ) else db.scalar(
                select(Stay).where(
                    Stay.room_id == room_id, Stay.status == "checked_out",
                    Stay.checkout_key.is_not(None),
                ).order_by(Stay.check_out.desc(), Stay.id.desc()).limit(1)
            )
            completed = db.scalar(
                select(Invoice).where(
                    Invoice.invoice_number == completed_stay.invoice_number
                )
            ) if completed_stay is not None else None
            if completed is not None:
                return _room_action_result(request,
                    f"Room {room.number} was already checked out; receipt {completed.invoice_number} was kept.",
                    "info",
                )
            raise ValueError("No active stay found for this room.")
        
        invoiced_invoice = db.scalar(
            select(Invoice).where(
                Invoice.invoice_number == stay.invoice_number,
                Invoice.status != "void",
            )
        ) if stay.invoice_number else None
        if invoiced_invoice is None:
            raise ValueError("Cut and issue the room receipt before checking out this stay.")
        try:
            paid_value = Decimal(amount_paid or "0")
        except InvalidOperation as exc:
            raise ValueError("Enter a valid amount received.") from exc
        if not paid_value.is_finite() or paid_value < 0:
            raise ValueError("Amount received cannot be negative.")
        if paid_value > 0 and payment_method not in _payment_methods(db):
            raise ValueError("Choose a valid payment method for the amount received.")
        
        if stay.guest_id is None or db.get(Guest, stay.guest_id) is None:
            raise ValueError("The active stay has no valid guest record.")
        guest = db.get(Guest, stay.guest_id)
        if guest is None:
            raise ValueError("The active stay has no valid guest record.")
        stays_to_checkout = [stay]
        for related_id in dict.fromkeys(also_checkout_stay_ids):
            related_stay = db.scalar(select(Stay).where(
                Stay.id == related_id, Stay.status == "checked_in"
            ).with_for_update())
            if related_stay is None:
                raise ValueError("One of the selected related rooms is no longer checked in. Refresh and try again.")
            same_guest = (
                related_stay.guest_id == stay.guest_id
                or (
                    _checkout_guest_name(stay, db)
                    and _checkout_guest_name(related_stay, db) == _checkout_guest_name(stay, db)
                )
            )
            if not same_guest or related_stay.invoice_number != stay.invoice_number:
                raise ValueError("You can only check out rooms belonging to this same guest and shared receipt.")
            if related_stay.id != stay.id:
                stays_to_checkout.append(related_stay)

        # Sync every selected room's folio charges before validating the
        # shared balance; sibling-room charges may have been added later.
        for checkout_stay in stays_to_checkout:
            _sync_stay_charges_to_invoice(db, checkout_stay, invoiced_invoice)

        balance = (
            Decimal(str(invoiced_invoice.balance)) if invoiced_invoice.balance is not None
            else Decimal("0.00")
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if paid_value > balance:
            raise ValueError(
                f"Amount received cannot exceed the outstanding invoice balance of {balance}."
            )

        now = local_now()
        issue_date = now.astimezone(timezone.utc).replace(tzinfo=None)
        checked_out_room_numbers = []
        for checkout_stay in stays_to_checkout:
            checkout_room = db.get(Room, checkout_stay.room_id)
            if checkout_room is None:
                raise ValueError("A selected room could not be found.")
            transition_stay(db, user, checkout_stay, "checked_out", reason="Checkout completed")
            checkout_stay.check_out = issue_date
            checkout_stay.nights = max(1, (_business_date(checkout_stay.expected_checkout or issue_date) - _business_date(checkout_stay.check_in)).days)
            checkout_room.status = "dirty"
            checkout_room.housekeeping_status = "dirty"
            checked_out_room_numbers.append(checkout_room.number)
            if checkout_stay.reservation_id:
                reservation = db.get(Reservation, checkout_stay.reservation_id)
                if reservation:
                    transition_reservation(db, user, reservation, "checked_out", reason="Checkout completed")
        if paid_value > 0:
            invoiced_invoice.paid_amount = (
                Decimal(str(invoiced_invoice.paid_amount)) + paid_value
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            invoiced_invoice.balance = (
                Decimal(str(invoiced_invoice.total)) - Decimal(str(invoiced_invoice.paid_amount))
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            invoiced_invoice.status = (
                "paid" if invoiced_invoice.balance <= 0
                else "partial" if invoiced_invoice.paid_amount > 0
                else "issued"
            )
            db.add(Payment(
                invoice=invoiced_invoice, amount=paid_value,
                method=payment_method, received_by=user.username,
                note=f"Balance settled at Room {room.number} checkout",
                invoice_number=invoiced_invoice.invoice_number,
                business_date=now.date().isoformat(), user_id=user.id,
                entry_type="payment", idempotency_key=f"checkout:{stay.id}:payment",
            ))
        
        for checkout_stay in stays_to_checkout:
            checkout_stay.checkout_key = f"checkout:stay:{checkout_stay.id}"
            _audit(db, user, "stay.check_out", "stay", str(checkout_stay.id),
                   f"checked out room {checkout_stay.room_number} for {guest.name}; receipt {invoiced_invoice.invoice_number} remains on the guest ledger")
        if not invoiced_invoice.checkout_key:
            invoiced_invoice.checkout_key = stay.checkout_key
        db.commit()
        room_list = ", ".join(str(number) for number in checked_out_room_numbers)
        remaining_balance = Decimal(str(invoiced_invoice.balance or 0)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP,
        )
        if paid_value > 0:
            message = (
                f"Room(s) {room_list} checked out. {paid_value:.2f} received; "
                f"{remaining_balance:.2f} remains due on receipt {invoiced_invoice.invoice_number}."
            )
        elif remaining_balance > 0:
            message = (
                f"Room(s) {room_list} checked out without collecting payment. "
                f"{remaining_balance:.2f} remains due on receipt {invoiced_invoice.invoice_number}."
            )
        else:
            message = f"Room(s) {room_list} checked out. Receipt {invoiced_invoice.invoice_number} is fully paid."
        return _room_action_result(request, message)
    
    except HTTPException as exc:
        db.rollback()
        if exc.status_code != 422:
            raise
        error_msg = exc.detail
        row = next((r for r in _room_board_data(db)["room_rows"] if r["room"].id == room_id), None)
        if row and row["stay"]:
            return render(request, "partials/room_checkout_modal.html", db, {
                "row": row, "error": error_msg,
                "payment_methods": _payment_methods(db),
                "payment_method_val": payment_method,
                "invoiced_invoice": invoiced_invoice,
                "checkout_stay_id": row["stay"].id,
                "related_checkout_stays": _related_checkout_stays(db, row["stay"], invoiced_invoice),
            }, status_code=200)
        raise
    except ValueError as exc:
        db.rollback()
        error_msg = str(exc)
        row = next((r for r in _room_board_data(db)["room_rows"] if r["room"].id == room_id), None)
        if row and row["stay"]:
            return render(request, "partials/room_checkout_modal.html", db, {
                "row": row, "error": error_msg,
                "payment_methods": _payment_methods(db),
                "payment_method_val": payment_method,
                "invoiced_invoice": invoiced_invoice,
                "checkout_stay_id": row["stay"].id,
                "related_checkout_stays": _related_checkout_stays(db, row["stay"], invoiced_invoice),
            }, status_code=200)
        raise HTTPException(404, error_msg) from exc


@app.get("/rooms/{room_id}/extend", response_class=HTMLResponse)
def room_extend_modal(request: Request, room_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    room = db.get(Room, room_id)
    stay = db.scalar(select(Stay).where(Stay.room_id == room_id, Stay.status == "checked_in"))
    if room is None or stay is None:
        raise HTTPException(404, "No active stay found for this room.")
    return render(request, "partials/room_extend_modal.html", db, {
        "room": room,
        "stay": stay,
        "checkout_local": local_datetime(stay.expected_checkout or stay.check_out, "%Y-%m-%dT%H:%M"),
    })


@app.post("/rooms/{room_id}/extend")
async def room_extend(request: Request, room_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    try:
        check_csrf(request, str(form.get("csrf_token", "")))
        room = lock_room(db, room_id)
        stay = db.scalar(
            select(Stay).where(Stay.room_id == room_id, Stay.status == "checked_in")
            .with_for_update()
        )
        if room is None or stay is None:
            raise ValueError("Only an active stay can be extended.")
        new_checkout = _parse_local_datetime(str(form.get("check_out", "")), "check-out")
        current_checkout = stay.expected_checkout or stay.check_out
        if current_checkout and new_checkout <= current_checkout:
            raise ValueError("The new check-out must be later than the current expected check-out.")
        if new_checkout <= local_now().astimezone(timezone.utc).replace(tzinfo=None):
            raise ValueError("The new check-out must be in the future.")
        # Only the added extension window should be checked. A stale confirmed
        # reservation overlapping the already-occupied dates must not block
        # extending beyond the current checkout.
        extension_start = current_checkout or stay.check_in
        overlap = db.scalar(select(Reservation.id).where(
            Reservation.room_id == room_id, Reservation.status == "confirmed",
            Reservation.check_in < new_checkout,
            Reservation.check_out > extension_start,
        ).limit(1))
        if overlap is not None:
            raise ValueError("This extension conflicts with a confirmed reservation.")
        old_checkout = current_checkout or stay.check_in
        old_nights = stay.nights
        stay.expected_checkout = new_checkout
        stay.nights = max(1, (_business_date(new_checkout) - _business_date(stay.check_in)).days)
        now_utc = local_now().astimezone(timezone.utc).replace(tzinfo=None)
        stay.updated_at = now_utc
        if stay.nights > old_nights:
            extension_invoice = None
            if stay.invoice_number:
                extension_invoice = db.scalar(select(Invoice).options(selectinload(Invoice.items)).where(
                    Invoice.invoice_number == stay.invoice_number, Invoice.status != "void",
                ).with_for_update())
            if extension_invoice is None:
                extension_invoice = db.scalar(select(Invoice).options(selectinload(Invoice.items)).where(
                    Invoice.stay_id == stay.id, Invoice.status != "void",
                ).order_by(Invoice.id.desc()).limit(1).with_for_update())
            if extension_invoice is not None:
                _sync_stay_invoice_extension(
                    db, stay, room, extension_invoice, old_checkout, new_checkout,
                    label="Manual stay extension", now_utc=now_utc,
                )
        _audit(db, user, "stay.extend", "stay", str(stay.id),
               f"room {room_id} expected check-out moved to {new_checkout.isoformat()}")
        db.commit()
        return _room_action_result(request, f'Room {room.number} stay extended.')
    except HTTPException as exc:
        db.rollback()
        if exc.status_code != 422:
            raise
        error_msg = exc.detail
        room = db.get(Room, room_id)
        stay = db.scalar(select(Stay).where(Stay.room_id == room_id, Stay.status == "checked_in"))
        if room is not None and stay is not None:
            return render(request, "partials/room_extend_modal.html", db, {
                "room": room, "stay": stay, "error": error_msg,
                "checkout_local": str(form.get("check_out", "")),
            }, status_code=200)
        raise
    except ValueError as exc:
        db.rollback()
        error_msg = str(exc)
        room = db.get(Room, room_id)
        stay = db.scalar(select(Stay).where(Stay.room_id == room_id, Stay.status == "checked_in"))
        if room is not None and stay is not None:
            return render(request, "partials/room_extend_modal.html", db, {
                "room": room, "stay": stay, "error": error_msg,
                "checkout_local": str(form.get("check_out", "")),
            }, status_code=200)
        raise HTTPException(404, error_msg)


@app.get("/rooms/{room_id}/charge", response_class=HTMLResponse)
def room_charge_modal(request: Request, room_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    room = db.get(Room, room_id)
    stay = db.scalar(select(Stay).where(Stay.room_id == room_id, Stay.status == "checked_in"))
    if room is None or stay is None:
        raise HTTPException(404, "Only an active stay can take charges.")
    return render(request, "partials/room_charge_modal.html", db, {
        "room": room, "stay": stay, "idempotency_key": secrets.token_urlsafe(32),
    })


@app.post("/rooms/{room_id}/charge")
async def room_add_charge(request: Request, room_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    room = db.get(Room, room_id)
    stay = db.scalar(select(Stay).where(Stay.room_id == room_id, Stay.status == "checked_in"))
    idempotency_key = str(form.get("idempotency_key", "")).strip()[:100]
    try:
        check_csrf(request, str(form.get("csrf_token", "")))
        if idempotency_key and db.scalar(select(RoomCharge.id).where(
            RoomCharge.idempotency_key == idempotency_key,
        )):
            return _room_action_result(request, "This room charge was already recorded.", "info")
        if room is None or stay is None:
            raise ValueError("Only an active stay can take charges.")
        description = str(form.get("description", "")).strip()[:240]
        category = str(form.get("category", "service"))
        if category not in {"food", "beverage", "laundry", "room", "service"}:
            raise ValueError("Choose a valid charge category.")
        try:
            quantity = Decimal(str(form.get("quantity", "1")))
            unit_price = Decimal(str(form.get("unit_price", "0")))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Quantity and rate must be valid numbers.") from exc
        if (
            not description or not quantity.is_finite() or not unit_price.is_finite()
            or quantity <= 0 or quantity > 365 or unit_price <= 0
            or unit_price > Decimal("9999999999.99")
        ):
            raise ValueError("Enter a description, positive quantity, and positive rate.")
        amount = (quantity * unit_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        charge = RoomCharge(
            stay_id=stay.id, room_number=room.number, description=description,
            category=category, quantity=quantity, unit_price=unit_price,
            amount=amount, charge_date=local_now().date().isoformat(),
            created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None),
            user_id=user.id, idempotency_key=idempotency_key or None,
        )
        db.add(charge)
        db.flush()
        linked_invoice = _invoice_linked_to_stay(db, stay)
        if linked_invoice is not None:
            _sync_stay_charges_to_invoice(db, stay, linked_invoice)
        _audit(db, user, "room_charge.create", "stay", str(stay.id),
               f"{description} {amount:.2f}")
        db.commit()
        return _room_action_result(request, f'Charge added to room {room.number}.')
    except HTTPException as exc:
        db.rollback()
        if exc.status_code != 422:
            raise
        if room is None or stay is None:
            raise HTTPException(404, "Only an active stay can take charges.")
        error_msg = exc.detail
        return render(request, "partials/room_charge_modal.html", db, {
            "room": room, "stay": stay, "error": error_msg,
            "description_val": str(form.get("description", "")),
            "quantity_val": str(form.get("quantity", "1")),
            "rate_val": str(form.get("unit_price", "")),
            "selected_category": str(form.get("category", "service")),
            "idempotency_key": idempotency_key or secrets.token_urlsafe(32),
        }, status_code=200)
    except IntegrityError as exc:
        db.rollback()
        if idempotency_key and db.scalar(select(RoomCharge.id).where(
            RoomCharge.idempotency_key == idempotency_key,
        )):
            return _room_action_result(request, "This room charge was already recorded.", "info")
        raise HTTPException(409, "The room folio changed while saving. Refresh and try again.") from exc
    except (InvalidOperation, ValueError) as exc:
        db.rollback()
        if room is None or stay is None:
            raise HTTPException(404, "Only an active stay can take charges.")
        error_msg = str(exc)
        return render(request, "partials/room_charge_modal.html", db, {
            "room": room, "stay": stay, "error": error_msg,
            "description_val": str(form.get("description", "")),
            "quantity_val": str(form.get("quantity", "1")),
            "rate_val": str(form.get("unit_price", "")),
            "selected_category": str(form.get("category", "service")),
            "idempotency_key": idempotency_key or secrets.token_urlsafe(32),
        }, status_code=200)


@app.get("/rooms/{room_id}/history", response_class=HTMLResponse)
def room_history_modal(request: Request, room_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    room = db.get(Room, room_id)
    if room is None:
        raise HTTPException(404, "Room not found.")
    stays = db.scalars(
        select(Stay).options(selectinload(Stay.guest))
        .where(Stay.room_id == room_id)
        .order_by(Stay.check_in.desc(), Stay.id.desc())
    ).all()
    return render(request, "partials/room_history_modal.html", db, {"room": room, "stays": stays})


@app.get("/rooms/{room_id}/photos", response_class=HTMLResponse)
def room_photos_modal(request: Request, room_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    room = db.get(Room, room_id)
    if room is None:
        raise HTTPException(404, "Room not found.")
    photos = _room_photo_gallery(room)
    return render(request, "partials/room_photos_modal.html", db,
                  {"room": room, "photos": photos})


@app.get("/rooms/{room_id}/rate", response_class=HTMLResponse)
def room_rate_modal(request: Request, room_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can change room rates.")
    room = db.get(Room, room_id)
    if room is None:
        raise HTTPException(404, "Room not found.")
    return render(request, "partials/room_rate_modal.html", db, {"room": room})


@app.post("/rooms/{room_id}/rate")
async def room_set_rate(request: Request, room_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can change room rates.")
    form = await request.form()
    try:
        check_csrf(request, str(form.get("csrf_token", "")))
        room = db.get(Room, room_id)
        rate = Decimal(str(form.get("nightly_rate", "")))
        if room is None:
            raise HTTPException(404, "Room not found.")
        if not rate.is_finite() or rate < 0 or rate > Decimal("9999999999.99"):
            raise ValueError("Room rate must be a valid non-negative amount.")
        if str(form.get("use_type_rate", "")).lower() in {"1", "on", "true"}:
            if room.room_type_item is None:
                raise ValueError("This room has no linked room type rate.")
            room.nightly_rate = room.room_type_item.rate
            room.nightly_rate_override = False
        else:
            room.nightly_rate = rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            room.nightly_rate_override = (
                room.room_type_item is None or room.nightly_rate != room.room_type_item.rate
            )
        rate_source = "custom override" if room.nightly_rate_override else "room type"
        _audit(
            db, user, "room.rate", "room", room.number,
            f"nightly rate set to {room.nightly_rate:.2f} ({rate_source})",
        )
        db.commit()
        return _room_action_result(request, f'Rate updated for room {room.number}.')
    except HTTPException:
        db.rollback()
        raise
    except (InvalidOperation, ValueError) as exc:
        db.rollback()
        room = db.get(Room, room_id)
        if room is None:
            raise HTTPException(404, "Room not found.")
        return render(request, "partials/room_rate_modal.html", db, {
            "room": room, "error": exc.detail if isinstance(exc, HTTPException) else str(exc),
            "rate_val": str(form.get("nightly_rate", "")),
            "use_type_rate_val": str(form.get("use_type_rate", "")).lower()
            in {"1", "on", "true"},
        }, status_code=200)


@app.post("/rooms/{room_id}/maintenance")
def room_set_maintenance(
    request: Request, room_id: int, state: str = Form("maintenance"),
    csrf_token: str = Form(""), db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can change maintenance status.")
    check_csrf(request, csrf_token)
    room = db.get(Room, room_id)
    if room is None:
        raise HTTPException(404, "Room not found.")
    if state not in {"maintenance", "clean"}:
        raise HTTPException(422, "Choose a valid maintenance state.")
    if room.status == "occupied" or db.scalar(
        select(Stay.id).where(Stay.room_id == room_id, Stay.status == "checked_in")
    ) is not None:
        raise HTTPException(409, "An occupied room cannot be marked as maintenance.")
    if state == "maintenance" and db.scalar(select(Reservation.id).where(
        Reservation.room_id == room_id, Reservation.status == "confirmed",
        Reservation.check_out > datetime.now(timezone.utc).replace(tzinfo=None),
    )) is not None:
        raise HTTPException(409, "A room with a confirmed reservation cannot be marked as maintenance.")
    room.housekeeping_status = state
    room.status = "maintenance" if state == "maintenance" else "available"
    _audit(db, user, "room.maintenance", "room", room.number, f"state set to {state}")
    db.commit()
    return _room_action_result(request, f'Room {room.number} marked {state}.')


@app.post("/rooms/{room_id}/clean")
def room_mark_clean(request: Request, room_id: int, csrf_token: str = Form(""), db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    check_csrf(request, csrf_token)
    room = db.get(Room, room_id)
    if room is None:
        raise HTTPException(404, "Room not found.")
    if db.scalar(select(Stay.id).where(Stay.room_id == room_id, Stay.status == "checked_in")):
        raise HTTPException(409, "An occupied room cannot be marked as clean.")
    if room.status == "dirty" or room.housekeeping_status in {"dirty", "needs_cleaning"}:
        room.status = "available"
        room.housekeeping_status = "clean"
        _audit(db, user, "room.housekeeping", "room", room.number, "housekeeping set to clean")
        db.commit()
        return _room_action_result(request, f'Room {room.number} marked clean.')
    return _room_action_result(request, "Room already clean.", "info")


@app.get("/rooms/inventory", response_class=HTMLResponse)
def room_inventory_page(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can manage room inventory.")
    rooms = db.scalars(select(Room).order_by(Room.active.desc(), Room.number)).all()
    room_types = db.scalars(
        select(CatalogItem).where(
            CatalogItem.category == "room", CatalogItem.active.is_(True),
        ).order_by(CatalogItem.sort_order, CatalogItem.name)
    ).all()
    return render(request, "room_inventory.html", db, {
        "rooms": rooms, "room_types": room_types,
    })


@app.post("/rooms/inventory")
async def room_inventory_create(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can manage room inventory.")
    form = await request.form()
    try:
        check_csrf(request, str(form.get("csrf_token", "")))
        number = str(form.get("number", "")).strip()
        room_type_id = str(form.get("room_type_id", "")).strip()
        floor = str(form.get("floor", "1")).strip()
        bed_type = str(form.get("bed_type", "")).strip()
        if not number or len(number) > 20:
            raise ValueError("Enter a room number within the allowed length.")
        if not floor or len(floor) > 30:
            raise ValueError("Enter a valid floor.")
        if len(bed_type) > 60:
            raise ValueError("Enter a bed type within 60 characters.")
        room_type = db.get(CatalogItem, int(room_type_id)) if room_type_id.isdigit() else None
        if room_type is None or room_type.category != "room" or not room_type.active:
            raise ValueError("Select an active room type from the catalog.")
        rate_input = str(form.get("nightly_rate", "")).strip()
        rate = Decimal(rate_input) if rate_input else room_type.rate
        if not rate.is_finite() or rate < 0 or rate > Decimal("9999999999.99"):
            raise ValueError("Nightly rate must be a valid non-negative amount.")
        rate = rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if db.scalar(select(Room.id).where(Room.number == number)) is not None:
            raise ValueError("That room number already exists.")
        room = Room(
            number=number, type=room_type.name, bed_type=bed_type, floor=floor,
            status="available", housekeeping_status="clean",
            nightly_rate=rate, nightly_rate_override=rate != room_type.rate,
            room_type_item=room_type, active=True,
        )
        db.add(room)
        db.flush()
        _audit(
            db, user, "room.create", "room", number,
            f"{room_type.name}, bed {bed_type or '—'}, floor {floor}",
        )
        db.commit()
        return RedirectResponse(toast_url("/rooms/inventory", f"Room {number} added to the inventory.", "success"), status_code=303)
    except (InvalidOperation, ValueError, HTTPException) as exc:
        db.rollback()
        if isinstance(exc, HTTPException):
            raise
        rooms = db.scalars(select(Room).order_by(Room.active.desc(), Room.number)).all()
        room_types = db.scalars(
            select(CatalogItem).where(
                CatalogItem.category == "room", CatalogItem.active.is_(True),
            ).order_by(CatalogItem.sort_order, CatalogItem.name)
        ).all()
        return render(request, "room_inventory.html", db, {
            "rooms": rooms, "room_types": room_types,
            "error": str(exc),
            "form_values": {
                "number": str(form.get("number", "")),
                "room_type_id": room_type_id,
                "floor": str(form.get("floor", "1")),
                "bed_type": bed_type,
                "nightly_rate": str(form.get("nightly_rate", "")),
            },
        }, status_code=200)


@app.get("/rooms/{room_id}/details", response_class=HTMLResponse)
def room_details_modal(request: Request, room_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can edit room details.")
    room = db.get(Room, room_id)
    if room is None:
        raise HTTPException(404, "Room not found.")
    room_types = db.scalars(
        select(CatalogItem).where(
            CatalogItem.category == "room",
            (CatalogItem.active.is_(True)) | (CatalogItem.id == room.room_type_item_id),
        ).order_by(CatalogItem.sort_order, CatalogItem.name)
    ).all()
    return render(request, "partials/room_details_modal.html", db, {
        "room": room, "room_types": room_types,
    })


@app.post("/rooms/{room_id}/details")
async def room_details_update(request: Request, room_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can edit room details.")
    form = await request.form()
    try:
        check_csrf(request, str(form.get("csrf_token", "")))
        room = db.get(Room, room_id)
        if room is None:
            raise HTTPException(404, "Room not found.")
        room_type_id = str(form.get("room_type_id", "")).strip()
        room_type = db.get(CatalogItem, int(room_type_id)) if room_type_id.isdigit() else None
        if room_type is None or room_type.category != "room" or not room_type.active:
            raise ValueError("Select an active room type from the catalog.")
        floor = str(form.get("floor", "")).strip()
        if not floor or len(floor) > 30:
            raise ValueError("Enter a floor within 30 characters.")
        bed_type = str(form.get("bed_type", room.bed_type or "")).strip()
        if len(bed_type) > 60:
            raise ValueError("Enter a bed type within 60 characters.")
        room.type = room_type.name
        room.room_type_item = room_type
        room.floor = floor
        room.bed_type = bed_type
        if not room.nightly_rate_override:
            room.nightly_rate = room_type.rate
        _audit(
            db, user, "room.update", "room", room.number,
            f"room type {room_type.name}, bed {bed_type or '—'}, floor {floor}",
        )
        db.commit()
        return Response(status_code=204, headers={"HX-Redirect": "/rooms/inventory"})
    except HTTPException:
        db.rollback()
        raise
    except ValueError as exc:
        db.rollback()
        room = db.get(Room, room_id)
        if room is None:
            raise HTTPException(404, "Room not found.")
        room_types = db.scalars(
            select(CatalogItem).where(
                CatalogItem.category == "room",
                CatalogItem.active.is_(True),
            ).order_by(CatalogItem.sort_order, CatalogItem.name)
        ).all()
        return render(request, "partials/room_details_modal.html", db, {
            "room": room, "room_types": room_types, "error": str(exc),
            "room_type_id": str(form.get("room_type_id", "")),
            "floor_val": str(form.get("floor", "")),
            "bed_type_val": str(form.get("bed_type", "")),
        }, status_code=200)


@app.post("/rooms/{room_id}/archive")
def room_inventory_archive(
    request: Request, room_id: int, csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can manage room inventory.")
    check_csrf(request, csrf_token)
    room = db.get(Room, room_id)
    if room is None:
        raise HTTPException(404, "Room not found.")
    if db.scalar(select(Stay.id).where(Stay.room_id == room_id, Stay.status == "checked_in")):
        raise HTTPException(409, "A room with an active stay cannot be archived.")
    if db.scalar(select(Reservation.id).where(
        Reservation.room_id == room_id, Reservation.status == "confirmed",
        Reservation.check_out > datetime.now(timezone.utc).replace(tzinfo=None),
    )):
        raise HTTPException(409, "A room with a future reservation cannot be archived.")
    room.active = False
    _audit(db, user, "room.archive", "room", room.number, "room removed from active inventory")
    db.commit()
    return RedirectResponse(toast_url("/rooms/inventory", f"Room {room.number} archived.", "warning"), status_code=303)


@app.post("/rooms/{room_id}/restore")
def room_inventory_restore(
    request: Request, room_id: int, csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can manage room inventory.")
    check_csrf(request, csrf_token)
    room = db.get(Room, room_id)
    if room is None:
        raise HTTPException(404, "Room not found.")
    if room.room_type_item is not None and not room.room_type_item.active:
        raise HTTPException(409, "Reactivate this room's room type before restoring the room.")
    room.active = True
    _audit(db, user, "room.restore", "room", room.number, "room returned to active inventory")
    db.commit()
    return RedirectResponse(toast_url("/rooms/inventory", f"Room {room.number} restored.", "success"), status_code=303)


@app.get("/rooms/{room_id}/reserve", response_class=HTMLResponse)
def room_reserve_modal(request: Request, room_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    room = db.get(Room, room_id)
    if (
        not room or not room.active
        or room.housekeeping_status in {"dirty", "needs_cleaning", "maintenance"}
        or room.status in {"dirty", "maintenance"}
    ):
        raise HTTPException(409, "This room is inactive, out of service, or awaiting cleaning.")
    active_stay = db.scalar(
        select(Stay).where(Stay.room_id == room.id, Stay.status == "checked_in")
        .order_by(Stay.check_in.desc(), Stay.id.desc()).limit(1)
    )
    default_checkin = local_now() + timedelta(days=1)
    if active_stay is not None:
        active_checkout = active_stay.expected_checkout or active_stay.check_out
        if active_checkout is not None:
            # Stay timestamps are stored as naive UTC; show the next booking
            # just after the current guest's expected departure in Kathmandu.
            default_checkin = (
                active_checkout.replace(tzinfo=timezone.utc).astimezone(BUSINESS_TZ_LOCAL)
                + timedelta(minutes=15)
            )
    return render(request, "partials/room_reserve_modal.html", db, {
        "room": room, "guests": db.scalars(
            select(Guest).where(Guest.active.is_(True)).order_by(Guest.name)
        ).all(),
        "idempotency_key": secrets.token_urlsafe(24),
        "checkin_local": default_checkin.strftime("%Y-%m-%dT%H:%M"),
        "checkout_local": (default_checkin + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
    })


@app.post("/rooms/{room_id}/reserve")
async def room_reserve(request: Request, room_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    idempotency_key = str(form.get("idempotency_key", "")).strip()[:80]
    if idempotency_key:
        existing = db.scalar(select(Reservation).where(Reservation.idempotency_key == idempotency_key))
        if existing is not None:
            return _room_action_result(request, f"Reservation already created for room {existing.room_number or room_id}.", "info")
    room = lock_room(db, room_id)
    if not room:
        raise HTTPException(404, "Room not found.")
    guests = db.scalars(
        select(Guest).where(Guest.active.is_(True)).order_by(Guest.name)
    ).all()

    try:
        if (
            not room.active
            or room.status in {"dirty", "maintenance"}
            or room.housekeeping_status in {"dirty", "needs_cleaning", "maintenance"}
        ):
            raise ValueError("This room is inactive, out of service, or awaiting cleaning.")
        guest_id = str(form.get("guest_id", "")).strip()
        guest = _guest_from_form(db, guest_id)
        if guest is not None and not guest.active:
            raise ValueError("Select an active guest.")
        name = str(form.get("guest_name", "")).strip()
        phone = str(form.get("phone", "")).strip()
        email = str(form.get("email", "")).strip()
        address = str(form.get("address", "")).strip()
        if len(name) > 160 or len(phone) > 40 or len(email) > 180 or len(address) > 240:
            raise ValueError("Guest name, phone, email, or address exceeds the allowed length.")
        if guest is None:
            if not name:
                raise ValueError("Enter a guest name to reserve this room.")
            guest = Guest(
                # Blank phone values must be NULL: phone is unique, and an
                # empty string would make every phone-less guest collide.
                name=name, phone=phone or None, email=email, address=address,
                created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None),
            )
            db.add(guest)
            try:
                db.flush()
            except IntegrityError as exc:
                db.rollback()
                if phone:
                    raise ValueError(
                        "A guest with this phone number already exists. Select that guest instead."
                    ) from exc
                raise
        elif email:
            guest.email = email
        check_in = _parse_local_datetime(str(form.get("check_in", "")), "check-in")
        check_out = _parse_local_datetime(str(form.get("check_out", "")), "check-out")
        if check_out <= check_in:
            raise ValueError("Expected check-out must be after check-in.")
        active_checkout = func.coalesce(Stay.expected_checkout, Stay.check_out)
        active_stay = db.scalar(select(Stay.id).where(
            Stay.room_id == room.id, Stay.status == "checked_in",
            Stay.check_in < check_out,
            or_(active_checkout.is_(None), active_checkout > check_in),
        ).limit(1))
        if active_stay is not None:
            raise ValueError("The requested dates overlap an active stay.")
        overlap = db.scalar(select(Reservation.id).where(
            Reservation.room_id == room.id,
            Reservation.status.in_(("confirmed", "checked_in")),
            Reservation.check_in < check_out,
            Reservation.check_out > check_in,
        ).limit(1))
        if overlap is not None:
            raise ValueError("The requested dates overlap another reservation.")
        try:
            rate = Decimal(str(form.get("nightly_rate", "")).strip() or str(room.nightly_rate))
            deposit = Decimal(str(form.get("deposit", "0")).strip() or "0")
        except InvalidOperation as exc:
            raise ValueError("Nightly rate and deposit must be valid amounts.") from exc
        max_amount = Decimal("9999999999.99")
        if (
            not rate.is_finite() or rate < 0 or rate > max_amount
            or not deposit.is_finite() or deposit < 0 or deposit > max_amount
        ):
            raise ValueError("Nightly rate and deposit must be non-negative valid amounts.")
        notes = str(form.get("notes", "")).strip()
        if len(notes) > 1000:
            raise ValueError("Reservation notes must be 1,000 characters or fewer.")
        rate = rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        deposit = deposit.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        reservation = Reservation(
            room_id=room.id,
            guest_id=guest.id,
            guest_name=name or guest.name,
            guest_phone=phone or guest.phone,
            guest_email=email or guest.email,
            guest_address=address or guest.address,
            guest_pan=guest.pan_vat_number,
            check_in=check_in,
            check_out=check_out,
            nightly_rate=rate,
            deposit=deposit,
            source="front desk",
            notes=notes,
            status="confirmed",
            idempotency_key=idempotency_key or None,
            business_date=_business_date(local_now().astimezone(timezone.utc).replace(tzinfo=None)).isoformat(),
            created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None),
            user_id=user.id,
        )
        db.add(reservation)
        # A future reservation must never replace the live occupancy state of
        # a room that still has an active guest. The reservation itself is
        # tracked separately and becomes the room's visible status only after
        # the current stay has checked out.
        if room.status == "available":
            room.status = "reserved"
        _audit(
            db, user, "reservation.create", "reservation", room.number,
            f"{guest.name} · {check_in.isoformat()} to {check_out.isoformat()}",
        )
        db.commit()
        message = f'Reservation created for room {room.number}.'
        if request.headers.get("HX-Request", "").lower() == "true":
            return _room_action_result(request, message)
        return RedirectResponse(toast_url("/rooms", message, "success"), status_code=303)
    except IntegrityError as exc:
        db.rollback()
        if idempotency_key:
            existing = db.scalar(select(Reservation).where(Reservation.idempotency_key == idempotency_key))
            if existing is not None:
                return _room_action_result(request, f"Reservation already created for room {existing.room_number or room_id}.", "info")
        raise HTTPException(409, "This reservation could not be saved because the room or guest data changed. Please retry.") from exc
    except (HTTPException, ValueError, InvalidOperation) as exc:
        db.rollback()
        error_msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return render(request, "partials/room_reserve_modal.html", db, {
            "room": room, "guests": guests,
            "idempotency_key": idempotency_key or secrets.token_urlsafe(24),
            "checkin_local": str(form.get("check_in", "")) or (local_now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
            "checkout_local": str(form.get("check_out", "")) or (local_now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M"),
            "error": error_msg,
            "guest_name_val": str(form.get("guest_name", "")),
            "phone_val": str(form.get("phone", "")),
            "email_val": str(form.get("email", "")),
            "address_val": str(form.get("address", "")),
            "selected_guest_id": str(form.get("guest_id", "")),
            "rate_val": str(form.get("nightly_rate", "")),
            "deposit_val": str(form.get("deposit", "")),
            "notes_val": str(form.get("notes", "")),
        }, status_code=200)


@app.get("/reservations/{reservation_id}/edit", response_class=HTMLResponse)
def reservation_edit_modal(request: Request, reservation_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    reservation = db.get(Reservation, reservation_id)
    if reservation is None:
        raise HTTPException(404, "Reservation not found.")
    if reservation.status != "confirmed":
        raise HTTPException(409, "Only reserved bookings can be edited.")
    room = db.get(Room, reservation.room_id)
    if room is None:
        raise HTTPException(404, "Reservation room not found.")
    return render(request, "partials/room_reserve_modal.html", db, {
        "room": room,
        "guests": db.scalars(select(Guest).where(Guest.active.is_(True)).order_by(Guest.name)).all(),
        "reservation_form_title": "Edit reservation",
        "reservation_form_action": f"/reservations/{reservation.id}/edit",
        "idempotency_key": "",
        "selected_guest_id": str(reservation.guest_id or ""),
        "guest_name_val": reservation.guest_name,
        "phone_val": reservation.guest_phone,
        "email_val": reservation.guest_email,
        "address_val": reservation.guest_address,
        "checkin_local": local_datetime(reservation.check_in, "%Y-%m-%dT%H:%M"),
        "checkout_local": local_datetime(reservation.check_out, "%Y-%m-%dT%H:%M"),
        "rate_val": str(reservation.nightly_rate),
        "deposit_val": str(reservation.deposit),
        "notes_val": reservation.notes,
    })


@app.post("/reservations/{reservation_id}/edit")
async def reservation_edit(request: Request, reservation_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    reservation = lock_reservation(db, reservation_id)
    if reservation is None:
        raise HTTPException(404, "Reservation not found.")
    room = lock_room(db, reservation.room_id)
    guests = db.scalars(select(Guest).where(Guest.active.is_(True)).order_by(Guest.name)).all()
    try:
        check_csrf(request, str(form.get("csrf_token", "")))
        if reservation.status != "confirmed":
            raise ValueError("Only reserved bookings can be edited.")
        if room is None or not room.active:
            raise ValueError("The reservation room is no longer active.")
        guest_id = str(form.get("guest_id", "")).strip()
        guest = _guest_from_form(db, guest_id)
        if guest_id and (not guest_id.isdigit() or guest is None):
            raise ValueError("The selected guest no longer exists. Refresh and try again.")
        if guest is not None and not guest.active:
            raise ValueError("Select an active guest.")
        name = str(form.get("guest_name", "")).strip()
        if guest is None and not name:
            raise ValueError("Enter a guest name to reserve this room.")
        if guest is None:
            guest = Guest(name=name, phone=str(form.get("phone", "")).strip() or None,
                          email=str(form.get("email", "")).strip(), address=str(form.get("address", "")).strip(),
                          created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None))
            db.add(guest)
            db.flush()
        check_in = _parse_local_datetime(str(form.get("check_in", "")), "check-in")
        check_out = _parse_local_datetime(str(form.get("check_out", "")), "check-out")
        if check_out <= check_in:
            raise ValueError("Expected check-out must be after check-in.")
        active_checkout = func.coalesce(Stay.expected_checkout, Stay.check_out)
        active_stay = db.scalar(select(Stay.id).where(
            Stay.room_id == room.id,
            Stay.status == "checked_in",
            Stay.check_in < check_out,
            or_(active_checkout.is_(None), active_checkout > check_in),
        ).limit(1))
        if active_stay is not None:
            raise ValueError("The requested dates overlap an active stay in this room.")
        overlap = db.scalar(select(Reservation.id).where(
            Reservation.room_id == room.id, Reservation.id != reservation.id,
            Reservation.status.in_(("confirmed", "checked_in")),
            Reservation.check_in < check_out, Reservation.check_out > check_in,
        ).limit(1))
        if overlap is not None:
            raise ValueError("The requested dates overlap another reservation.")
        rate = Decimal(str(form.get("nightly_rate", "") or room.nightly_rate)).quantize(Decimal("0.01"))
        deposit = Decimal(str(form.get("deposit", "0") or "0")).quantize(Decimal("0.01"))
        if rate < 0 or deposit < 0:
            raise ValueError("Nightly rate and deposit must be non-negative.")
        reservation.guest_id = guest.id
        reservation.guest_name = name or guest.name
        reservation.guest_phone = str(form.get("phone", "")).strip() or (guest.phone or "")
        reservation.guest_email = str(form.get("email", "")).strip() or (guest.email or "")
        reservation.guest_address = str(form.get("address", "")).strip() or (guest.address or "")
        reservation.check_in = check_in
        reservation.check_out = check_out
        reservation.nightly_rate = rate
        reservation.deposit = deposit
        reservation.notes = str(form.get("notes", "")).strip()[:1000]
        if reservation.deposit_status == "forfeited" and deposit > 0:
            reservation.deposit_status = "unapplied"
        _audit(db, user, "reservation.edit", "reservation", str(reservation.id), "reservation details updated")
        db.commit()
        return _room_action_result(request, f"Reservation for room {room.number} updated.")
    except (HTTPException, ValueError, InvalidOperation, IntegrityError) as exc:
        db.rollback()
        return render(request, "partials/room_reserve_modal.html", db, {
            "room": room, "guests": guests, "error": str(getattr(exc, "detail", exc)),
            "reservation_form_title": "Edit reservation",
            "reservation_form_action": f"/reservations/{reservation.id}/edit",
            "idempotency_key": "", "selected_guest_id": str(form.get("guest_id", "")),
            "guest_name_val": str(form.get("guest_name", "")), "phone_val": str(form.get("phone", "")),
            "email_val": str(form.get("email", "")), "address_val": str(form.get("address", "")),
            "checkin_local": str(form.get("check_in", "")), "checkout_local": str(form.get("check_out", "")),
            "rate_val": str(form.get("nightly_rate", "")), "deposit_val": str(form.get("deposit", "")),
            "notes_val": str(form.get("notes", "")),
        }, status_code=200)


@app.get("/reservations/new", response_class=HTMLResponse)
def reservation_group_form(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    rooms = db.scalars(
        select(Room).where(
            Room.active.is_(True),
            Room.status.not_in(("dirty", "maintenance")),
            Room.housekeeping_status.not_in(("dirty", "needs_cleaning", "maintenance")),
        ).order_by(Room.floor, Room.number)
    ).all()
    guests = db.scalars(
        select(Guest).where(Guest.active.is_(True)).order_by(Guest.name)
    ).all()
    return render(request, "reservation_group.html", db, {
        "rooms": rooms,
        "guests": guests,
        "checkin_local": (local_now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
        "checkout_local": (local_now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M"),
        "group_submission_key": secrets.token_urlsafe(24),
    })


@app.post("/reservations/group")
async def reservation_group_create(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    group_id = str(form.get("group_submission_key", "")).strip()[:80]
    existing_group = db.scalar(select(Reservation).where(Reservation.booking_group_id == group_id)) if group_id else None
    if existing_group is not None:
        return RedirectResponse(toast_url(
            "/reservations?status=confirmed",
            "This shared booking was already saved; no duplicate rooms were reserved.", "info",
        ), status_code=303)

    try:
        room_ids = []
        for raw in form.getlist("room_ids"):
            value = str(raw).strip()
            if not value.isdigit():
                raise ValueError("Select valid rooms for this shared booking.")
            room_id = int(value)
            if room_id not in room_ids:
                room_ids.append(room_id)
        if not room_ids:
            raise ValueError("Select at least one room.")
        if len(room_ids) > 30:
            raise ValueError("A shared booking can include up to 30 rooms at a time.")

        guest_id_raw = str(form.get("guest_id", "")).strip()
        guest = _guest_from_form(db, guest_id_raw)
        if guest_id_raw and (not guest_id_raw.isdigit() or guest is None):
            raise ValueError("The selected guest no longer exists. Refresh and try again.")
        name = str(form.get("guest_name", "")).strip()[:160]
        phone = str(form.get("phone", "")).strip()[:40]
        email = str(form.get("email", "")).strip()[:180]
        address = str(form.get("address", "")).strip()[:240]
        if guest is None:
            if not name:
                raise ValueError("Select an existing guest or enter a guest name.")
            guest = Guest(
                name=name, phone=phone or None, email=email, address=address,
                created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None),
            )
            db.add(guest)
            db.flush()
        elif not guest.active:
            raise ValueError("Select an active guest.")
        else:
            if email:
                guest.email = email
            if address:
                guest.address = address

        check_in = _parse_local_datetime(str(form.get("check_in", "")), "check-in")
        check_out = _parse_local_datetime(str(form.get("check_out", "")), "check-out")
        if check_out <= check_in:
            raise ValueError("Expected check-out must be after check-in.")
        notes = str(form.get("notes", "")).strip()
        if len(notes) > 1000:
            raise ValueError("Reservation notes must be 1,000 characters or fewer.")
        try:
            deposit_each = Decimal(str(form.get("deposit_per_room", "0") or "0"))
        except InvalidOperation as exc:
            raise ValueError("Deposit per room must be a valid amount.") from exc
        if not deposit_each.is_finite() or deposit_each < 0 or deposit_each > Decimal("9999999999.99"):
            raise ValueError("Deposit per room must be a non-negative valid amount.")
        deposit_each = deposit_each.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        selected_rooms = []
        active_checkout = func.coalesce(Stay.expected_checkout, Stay.check_out)
        for room_id in room_ids:
            room = lock_room(db, room_id)
            if room is None or not room.active:
                raise ValueError("One of the selected rooms is no longer active. Refresh and try again.")
            if room.status in {"dirty", "maintenance"} or room.housekeeping_status in {"dirty", "needs_cleaning", "maintenance"}:
                raise ValueError(f"Room {room.number} is out of service or awaiting cleaning.")
            active_stay = db.scalar(select(Stay.id).where(
                Stay.room_id == room.id, Stay.status == "checked_in",
                Stay.check_in < check_out,
                or_(active_checkout.is_(None), active_checkout > check_in),
            ).limit(1))
            if active_stay is not None:
                raise ValueError(f"Room {room.number} has an overlapping active stay.")
            overlap = db.scalar(select(Reservation.id).where(
                Reservation.room_id == room.id,
                Reservation.status.in_(("confirmed", "checked_in")),
                Reservation.check_in < check_out, Reservation.check_out > check_in,
            ).limit(1))
            if overlap is not None:
                raise ValueError(f"Room {room.number} is already reserved for part of these dates.")
            selected_rooms.append(room)

        now_utc = local_now().astimezone(timezone.utc).replace(tzinfo=None)
        business_date = _business_date(now_utc).isoformat()
        group_id = group_id or secrets.token_urlsafe(24)
        for room in selected_rooms:
            reservation = Reservation(
                room_id=room.id, guest_id=guest.id,
                guest_name=name or guest.full_name or guest.name,
                guest_phone=phone or guest.phone or "",
                guest_email=email or guest.email or "",
                guest_address=address or guest.address or "",
                guest_pan=guest.pan_vat_number or "",
                check_in=check_in, check_out=check_out,
                nightly_rate=Decimal(str(room.nightly_rate)).quantize(Decimal("0.01")),
                deposit=deposit_each, source="front desk", notes=notes,
                status="confirmed", booking_group_id=group_id,
                idempotency_key=f"{group_id}:{room.id}"[:80],
                business_date=business_date, created_at=now_utc, user_id=user.id,
            )
            db.add(reservation)
            if room.status == "available":
                room.status = "reserved"
            _audit(db, user, "reservation.create", "reservation", room.number,
                   f"shared booking {group_id} · {guest.name} · {check_in.isoformat()} to {check_out.isoformat()}")
        db.commit()
        room_labels = ", ".join(room.number for room in selected_rooms)
        message = (
            f"Shared booking created for {len(selected_rooms)} rooms ({room_labels}). "
            "Check in each room, then add all occupied rooms to one Billing receipt."
        )
        return RedirectResponse(toast_url("/reservations?status=confirmed", message, "success"), status_code=303)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "The shared booking could not be saved because room or guest data changed. Refresh and retry.") from exc
    except (HTTPException, ValueError, InvalidOperation) as exc:
        db.rollback()
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(422, str(exc)) from exc


@app.get("/reservations", response_class=HTMLResponse)
def reservations_page(
    request: Request,
    status: str = "confirmed",
    room: str = "",
    check_in: str = "",
    check_out: str = "",
    db: Session = Depends(get_db),
):
    user_or_redirect(request, db)
    statuses = {"all", "confirmed", "checked_in", "checked_out", "cancelled"}
    if status not in statuses:
        raise HTTPException(422, "Select a valid reservation status.")
    try:
        start_date = date.fromisoformat(check_in) if check_in else None
        end_date = date.fromisoformat(check_out) if check_out else None
    except ValueError as exc:
        raise HTTPException(422, "Enter valid reservation filter dates.") from exc
    if start_date and end_date and end_date < start_date:
        raise HTTPException(422, "The end date must be on or after the start date.")
    room_filter = room.strip()
    if len(room_filter) > 20:
        raise HTTPException(422, "Room search must be 20 characters or fewer.")
    query = select(Reservation).options(
        selectinload(Reservation.room), selectinload(Reservation.guest),
    ).order_by(Reservation.check_in.desc(), Reservation.id.desc())
    if status != "all":
        query = query.where(Reservation.status == status)
    if room_filter:
        query = query.join(Room).where(Room.number.ilike(f"%{room_filter}%"))
    if start_date:
        query = query.where(
            Reservation.check_out >= datetime.combine(start_date, time.min)
        )
    if end_date:
        query = query.where(
            Reservation.check_in < datetime.combine(end_date + timedelta(days=1), time.min)
        )
    reservation_rows = db.scalars(query).all()
    group_counts: dict[str, int] = {}
    group_ids = {row.booking_group_id for row in reservation_rows if row.booking_group_id}
    if group_ids:
        for group_id, count in db.execute(
            select(Reservation.booking_group_id, func.count(Reservation.id))
            .where(Reservation.booking_group_id.in_(group_ids))
            .group_by(Reservation.booking_group_id)
        ).all():
            if group_id:
                group_counts[group_id] = int(count)
    return render(request, "reservations.html", db, {
        "reservations": reservation_rows,
        "booking_group_counts": group_counts,
        "status_filter": status,
        "room_filter": room_filter,
        "check_in_filter": check_in,
        "check_out_filter": check_out,
        "cancelled": request.query_params.get("cancelled") == "1",
    })


@app.post("/reservations/{reservation_id}/cancel")
async def reservation_cancel(
    request: Request, reservation_id: int, db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    reservation = lock_reservation(db, reservation_id)
    if reservation is None:
        raise HTTPException(404, "Reservation not found.")
    if reservation.status == "cancelled":
        return RedirectResponse(toast_url("/reservations?status=all&cancelled=1", "Reservation was already cancelled.", "info"), status_code=303)
    if reservation.status != "confirmed":
        raise HTTPException(409, "Only reserved bookings can be cancelled.")
    reason = str(form.get("cancel_reason", "")).strip()
    if not reason:
        raise HTTPException(422, "A cancellation reason is required.")
    if len(reason) > 1000:
        raise HTTPException(422, "Cancellation reason must be 1,000 characters or fewer.")
    room = lock_room(db, reservation.room_id)
    transition_reservation(db, user, reservation, "cancelled", reason=reason)
    # A cancelled booking must not leave unpaid future reminders active.
    # Advances already received are deliberately retained for a separately
    # authorized refund/reversal rather than silently erased.
    db.execute(update(FuturePayment).where(
        FuturePayment.reservation_id == reservation.id,
        FuturePayment.status == "scheduled",
    ).values(status="cancelled"))
    if reservation.deposit > 0 and reservation.deposit_status != "forfeited":
        reservation.deposit_status = "forfeited"
        now = local_now()
        db.add(Refund(
            invoice_id=None, invoice_number="", kind="deposit_forfeiture", method="N/A",
            amount=reservation.deposit, reason=f"Deposit forfeited: {reason}",
            refunded_at=now.astimezone(timezone.utc).replace(tzinfo=None),
            business_date=now.date().isoformat(), user_id=user.id,
            created_at=now.astimezone(timezone.utc).replace(tzinfo=None),
        ))
    if room is not None and room.status == "reserved":
        remaining_reservation = db.scalar(select(Reservation.id).where(
            Reservation.room_id == room.id,
            Reservation.status == "confirmed",
            Reservation.id != reservation.id,
        ).limit(1))
        if remaining_reservation is None:
            room.status = "available"
    _audit(db, user, "reservation.cancel", "reservation", str(reservation.id),
           f"{reservation.guest_name} · deposit {money(reservation.deposit)} forfeited · {reason}")
    db.commit()
    return RedirectResponse(toast_url("/reservations?status=all&cancelled=1", "Reservation cancelled.", "warning"), status_code=303)


@app.post("/reservations/{reservation_id}/cancel-checkin")
async def reservation_cancel_checkin(
    request: Request, reservation_id: int, db: Session = Depends(get_db),
):
    """Undo an active reservation check-in without creating revenue."""
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    reservation = lock_reservation(db, reservation_id)
    if reservation is None:
        raise HTTPException(404, "Reservation not found.")
    if reservation.status == "confirmed":
        return RedirectResponse(toast_url("/reservations?status=confirmed", "Check-in was already undone.", "info"), status_code=303)
    if reservation.status != "checked_in":
        raise HTTPException(409, "Only checked-in reservations can be undone.")
    reason = str(form.get("cancel_reason", "")).strip()
    if not reason:
        raise HTTPException(422, "A reason is required to undo check-in.")

    stay = db.scalar(select(Stay).where(Stay.reservation_id == reservation.id, Stay.status == "checked_in"))
    if stay is None:
        raise HTTPException(409, "No active check-in is linked to this reservation.")
    if _stay_has_shared_billing(db, stay):
        raise HTTPException(
            409,
            "This room is part of a shared multi-room bill. Undoing one check-in could invalidate "
            "the other room's charges; use the normal checkout workflow instead.",
        )

    room = lock_room(db, stay.room_id)
    invoice = db.scalar(select(Invoice).where(Invoice.stay_id == stay.id, Invoice.status != "void"))
    if invoice is not None:
        _reverse_invoice_payments(db, user, invoice, reason)
        if invoice.is_draft or invoice.status == "draft":
            db.delete(invoice)
        else:
            invoice.status = "void"

    transition_stay(db, user, stay, "cancelled", reason=reason)
    stay.check_out = local_now().astimezone(timezone.utc).replace(tzinfo=None)
    transition_reservation(db, user, reservation, "confirmed", reason=reason)
    if room is not None:
        room.status = reservation.pre_checkin_room_status or "available"
        room.housekeeping_status = reservation.pre_checkin_housekeeping_status or "clean"
    reservation.cancel_reason = reason
    _audit(db, user, "reservation.undo_checkin", "reservation", str(reservation.id), reason)
    db.commit()
    return RedirectResponse(
        toast_url("/reservations?status=confirmed", "Check-in undone; reservation restored.", "warning"),
        status_code=303,
    )


@app.post("/rooms/{room_id}/cancel-checkin")
async def room_cancel_checkin(
    request: Request, room_id: int, db: Session = Depends(get_db),
):
    """Cancel a walk-in or reserved active check-in from the room board."""
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    room = db.get(Room, room_id)
    stay = db.scalar(select(Stay).where(Stay.room_id == room_id, Stay.status == "checked_in"))
    if room is None or stay is None:
        return RedirectResponse(toast_url("/rooms", "Check-in was already undone.", "info"), status_code=303)
    if _stay_has_shared_billing(db, stay):
        raise HTTPException(
            409,
            "This room is part of a shared multi-room bill. Undoing one check-in could invalidate "
            "the other room's charges; use the normal checkout workflow instead.",
        )
    reason = str(form.get("cancel_reason", "")).strip()
    if not reason:
        raise HTTPException(422, "A reason is required to undo check-in.")
    invoice = db.scalar(select(Invoice).where(Invoice.stay_id == stay.id, Invoice.status != "void"))
    if invoice is not None:
        _reverse_invoice_payments(db, user, invoice, reason)
        if invoice.is_draft or invoice.status == "draft":
            db.delete(invoice)
        else:
            invoice.status = "void"
    transition_stay(db, user, stay, "cancelled", reason=reason)
    stay.check_out = local_now().astimezone(timezone.utc).replace(tzinfo=None)
    if stay.reservation_id:
        reservation = lock_reservation(db, stay.reservation_id)
        if reservation and reservation.status == "checked_in":
            transition_reservation(db, user, reservation, "confirmed", reason=reason)
            room.status = reservation.pre_checkin_room_status or "available"
            room.housekeeping_status = reservation.pre_checkin_housekeeping_status or "clean"
            reservation.cancel_reason = reason
        else:
            room.status = "available"
            room.housekeeping_status = "clean"
    else:
        room.status = "available"
        room.housekeeping_status = "clean"
    _audit(db, user, "stay.undo_checkin", "stay", str(stay.id), reason)
    db.commit()
    return RedirectResponse(
        toast_url("/rooms", "Check-in undone; room restored.", "warning"),
        status_code=303,
    )


def _orders_context(
    db: Session, status: str = "open", kind: str = "all", q: str = "",
) -> dict:
    status = status if status in {"open", "all", *ORDER_STATUSES} else "open"
    kind = kind if kind in {"all", *KIND_LABELS} else "all"
    q = q.strip()[:80]
    query = select(Order).options(selectinload(Order.items)).order_by(
        Order.created_at.desc(), Order.id.desc(),
    )
    if status == "open":
        query = query.where(Order.status.in_(OPEN_STATUSES))
    elif status != "all":
        query = query.where(Order.status == status)
    if kind != "all":
        query = query.where(Order.kind == kind)
    if q:
        term = f"%{q}%"
        query = query.where(or_(
            Order.order_number.ilike(term), Order.customer_name.ilike(term),
            Order.customer_phone.ilike(term), Order.room_number.ilike(term),
        ))
    orders = db.scalars(query.limit(200)).all()

    status_counts = dict(db.execute(
        select(Order.status, func.count(Order.id)).group_by(Order.status)
    ).all())
    start, end = business_window(local_now().date())
    completed_today = db.scalar(select(func.count(Order.id)).where(
        Order.status == "completed", Order.closed_at >= start, Order.closed_at < end,
    )) or 0
    metrics = {
        "new": int(status_counts.get("new", 0)),
        "active": sum(int(status_counts.get(name, 0)) for name in ("confirmed", "preparing", "ready")),
        "ready": int(status_counts.get("ready", 0)),
        "completed_today": int(completed_today),
    }

    return {
        "orders": orders,
        "metrics": metrics,
        "status_counts": status_counts,
        "status_filter": status,
        "kind_filter": kind,
        "q": q,
        "status_labels": STATUS_LABELS,
        "status_badges": STATUS_BADGES,
        "kind_labels": KIND_LABELS,
        "fulfilment_labels": FULFILMENT_LABELS,
        "open_statuses": OPEN_STATUSES,
        "item_summary": item_summary,
    }


@app.get("/orders/{order_id}", response_class=HTMLResponse)
def order_detail(request: Request, order_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    order = db.scalar(
        select(Order).options(selectinload(Order.items)).where(Order.id == order_id)
    )
    if order is None:
        raise HTTPException(404, "Order not found.")
    errors = {
        "status": "That status change is not allowed from the order's current state.",
    }
    return render(request, "order_detail.html", db, {
        "order": order,
        "available_statuses": [
            name for name in ORDER_STATUSES if can_transition(order.status, name)
        ],
        "primary_status": next_status(order.status),
        "status_labels": STATUS_LABELS,
        "status_badges": STATUS_BADGES,
        "kind_labels": KIND_LABELS,
        "fulfilment_labels": FULFILMENT_LABELS,
        "item_summary": item_summary,
        "error": errors.get(request.query_params.get("error", ""), ""),
    })


@app.post("/orders/{order_id}/status")
def order_set_status(
    request: Request, order_id: int, status: str = Form(""),
    note: str = Form(""), csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    check_csrf(request, csrf_token)
    order = db.get(Order, order_id)
    if order is None:
        raise HTTPException(404, "Order not found.")
    if not can_transition(order.status, status):
        return RedirectResponse(toast_url(
            f"/orders/{order_id}?error=status",
            "That status change is not allowed from the order's current state.",
            "error",
        ), status_code=303)
    note = note.strip()
    if len(note) > 500:
        raise HTTPException(422, "The staff note must be 500 characters or fewer.")
    previous = order.status
    now = models.utcnow()
    values = {"status": status, "updated_at": now, "user_id": user.id}
    if status in {"completed", "cancelled"}:
        values["closed_at"] = now
    if note:
        values["notes"] = f"{order.notes}\nStaff: {note}".strip()[-2000:]
    changed = db.execute(
        update(Order).where(Order.id == order.id, Order.status == previous).values(**values)
    )
    if changed.rowcount == 0:
        db.rollback()
        raise HTTPException(409, "This order changed on another device. Refresh and retry.")
    _audit(db, user, "order.status", "order", order.order_number,
           f"{previous} → {status}" + (f" · {note}" if note else ""))
    db.commit()
    message = f"Order {order.order_number} marked {STATUS_LABELS.get(status, status).lower()}."
    return RedirectResponse(toast_url(
        f"/orders/{order_id}", message, "success",
    ), status_code=303)


def _customer_page_data(db: Session, q: str = "") -> dict:
    invoice_stats = select(
        Invoice.guest_id.label("guest_id"),
        func.count(Invoice.id).label("invoice_count"),
        func.coalesce(func.sum(Invoice.total), 0).label("total_billed"),
    ).group_by(Invoice.guest_id).subquery()
    query = select(
        Guest,
        func.coalesce(invoice_stats.c.invoice_count, 0),
        func.coalesce(invoice_stats.c.total_billed, 0),
    ).outerjoin(invoice_stats, invoice_stats.c.guest_id == Guest.id).where(
        Guest.active.is_(True)
    ).order_by(Guest.name)
    if q.strip():
        term = f"%{q.strip()}%"
        query = query.where(or_(
            Guest.name.ilike(term),
            Guest.phone.ilike(term),
            Guest.email.ilike(term),
            Guest.pan_vat_number.ilike(term),
        ))
    rows = [
        (guest, count, total) for guest, count, total in db.execute(query.limit(1000)).all()
        if not _is_demo_guest(guest)
    ][:300]
    return {
        "customers": [
            {"guest": guest, "invoice_count": int(count), "total_billed": total}
            for guest, count, total in rows
        ],
        "q": q,
    }


@app.get("/customers", response_class=HTMLResponse)
def customers_page(request: Request, q: str = "", db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    return render(request, "customers.html", db, _customer_page_data(db, q))


@app.post("/customers")
def create_customer(
    request: Request, name: str = Form(""), phone: str = Form(""),
    email: str = Form(""), id_type: str = Form(""), id_number: str = Form(""),
    address: str = Form(""), pan_vat_number: str = Form(""),
    customer_type: str = Form("individual"),
    csrf_token: str = Form(""), db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    form_values = {
        "name": name, "phone": phone, "email": email, "id_type": id_type,
        "id_number": id_number, "address": address, "pan_vat_number": pan_vat_number,
        "customer_type": customer_type,
    }
    try:
        check_csrf(request, csrf_token)
    except HTTPException:
        data = _customer_page_data(db)
        data.update({"error": "Form expired. Please try again.", "form_values": form_values})
        return render(request, "customers.html", db, {
            **data,
        }, status_code=403)
    name = name.strip()
    if not name:
        data = _customer_page_data(db)
        data.update({"error": "Guest name is required.", "form_values": form_values})
        return render(request, "customers.html", db, data, status_code=422)
    if customer_type not in {"individual", "business"}:
        data = _customer_page_data(db)
        data.update({"error": "Choose an individual or business guest type.", "form_values": form_values})
        return render(request, "customers.html", db, data, status_code=422)

    phone_value = phone.strip()[:40]
    guest = db.scalar(select(Guest).where(
        Guest.active.is_(True), Guest.name == name[:160], Guest.phone == phone_value,
    ))
    if guest is None:
        guest = Guest(name=name[:160], phone=phone_value,
                      created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None))
        db.add(guest)
    guest.email = email.strip()[:180] or guest.email
    guest.id_type = id_type.strip()[:40] or guest.id_type
    guest.id_number = id_number.strip()[:100] or guest.id_number
    guest.address = address.strip()[:240] or guest.address
    guest.pan_vat_number = pan_vat_number.strip()[:80] or guest.pan_vat_number
    guest.customer_type = customer_type
    db.flush()
    _audit(db, user, "customer.save", "guest", str(guest.id), "Guest profile saved.")
    db.commit()
    return RedirectResponse(toast_url("/customers?created=1", "Customer added.", "success"), status_code=303)


@app.get("/customers/{guest_id}/edit", response_class=HTMLResponse)
def edit_customer_page(request: Request, guest_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    guest = db.get(Guest, guest_id)
    if guest is None:
        raise HTTPException(404, "Guest not found.")
    return render(request, "customer_edit.html", db, {"guest": guest})


@app.post("/customers/{guest_id}/edit")
def edit_customer(
    request: Request, guest_id: int, name: str = Form(""), phone: str = Form(""),
    email: str = Form(""), id_type: str = Form(""), id_number: str = Form(""),
    address: str = Form(""), pan_vat_number: str = Form(""),
    customer_type: str = Form("individual"), csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    check_csrf(request, csrf_token)
    guest = db.get(Guest, guest_id)
    if guest is None:
        raise HTTPException(404, "Guest not found.")
    name = name.strip()
    if not name:
        raise HTTPException(422, "Guest name is required.")
    if customer_type not in {"individual", "business"}:
        raise HTTPException(422, "Choose an individual or business guest type.")
    guest.name = name[:160]
    guest.phone = phone.strip()[:40]
    guest.email = email.strip()[:180]
    guest.id_type = id_type.strip()[:40]
    guest.id_number = id_number.strip()[:100]
    guest.address = address.strip()[:240]
    guest.pan_vat_number = pan_vat_number.strip()[:80]
    guest.customer_type = customer_type
    _audit(db, user, "customer.update", "guest", str(guest.id), "Guest profile updated.")
    db.commit()
    return RedirectResponse(toast_url("/customers?updated=1", "Customer details updated.", "success"), status_code=303)


@app.post("/customers/{guest_id}/deactivate")
def deactivate_customer(
    request: Request, guest_id: int, csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can deactivate guests.")
    check_csrf(request, csrf_token)
    guest = db.get(Guest, guest_id)
    if guest is None:
        raise HTTPException(404, "Guest not found.")
    guest.active = False
    _audit(db, user, "customer.deactivate", "guest", str(guest.id), "Guest deactivated; receipt history retained.")
    db.commit()
    return RedirectResponse(toast_url("/customers?deactivated=1", "Customer deactivated.", "warning"), status_code=303)


@app.get("/invoices", response_class=HTMLResponse)
def invoices_page(request: Request, q: str = "", status: str = "all", room_id: int | None = None,
                  guest_id: int | None = None,
                  db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    query = select(Invoice).options(selectinload(Invoice.guest), selectinload(Invoice.room)).order_by(Invoice.issue_date.desc())
    selected_guest = None
    selected_room = None
    if guest_id is not None:
        selected_guest = db.get(Guest, guest_id)
        if selected_guest is None:
            raise HTTPException(404, "Guest not found.")
        query = query.where(Invoice.guest_id == guest_id)
    if q.strip():
        term = f"%{q.strip()}%"
        query = query.outerjoin(Guest).outerjoin(Room).where(
            or_(Invoice.invoice_number.ilike(term), Guest.name.ilike(term), Room.number.ilike(term))
        )
    if status in {"issued", "partial", "paid", "void", "draft"}:
        query = query.where(Invoice.status == status)
    if status == "outstanding":
        query = query.where(Invoice.status.in_(("issued", "partial")), Invoice.balance > 0)
    if room_id is not None:
        selected_room = db.get(Room, room_id)
        if selected_room is None:
            raise HTTPException(404, "Room not found.")
        query = query.outerjoin(Stay, Stay.invoice_number == Invoice.invoice_number).where(
            or_(Invoice.room_id == room_id, Stay.room_id == room_id),
        ).distinct()
    invoices = [
        invoice for invoice in db.scalars(query.limit(1000)).all()
        if not _is_demo_invoice(invoice)
    ][:300]
    room_number_label = selected_room.number if selected_room else ""
    return render(request, "invoices.html", db,
                   {"invoices": invoices, "q": q,
                    "status_filter": status, "room_id": room_id,
                    "guest_id": guest_id, "selected_guest": selected_guest,
                    "selected_room": selected_room,
                    "room_number_label": room_number_label})


def _billing_page_data(db: Session) -> dict:
    settings = _billing_settings(db)
    return {
        "rooms": [room for room in db.scalars(
            select(Room).where(Room.active.is_(True)).order_by(Room.number)
        ).all() if not _is_demo_room(room)],
        "printer_logo_src": _printer_logo_source(settings),
        "catalog": db.scalars(select(CatalogItem).where(CatalogItem.active.is_(True)).order_by(CatalogItem.category, CatalogItem.sort_order, CatalogItem.name)).all(),
        "guests": [guest for guest in db.scalars(
            select(Guest).order_by(Guest.name)
        ).all() if not _is_demo_guest(guest)],
        "today": local_now().date().isoformat(),
        "invoice_number": _next_billing_number(db),
        "billing_settings": settings,
        "invoice_language_default": (
            "Nepali" if settings.get("invoice_language", "en").lower() in {"ne", "nepali"}
            else "English"
        ),
        "invoice_copy_default": settings.get("invoice_copy", "Customer Copy"),
        "payment_terms_default": settings.get("payment_terms", "Payment due on presentation."),
        "payment_methods": _payment_methods(db),
        "occupied_stays": _occupied_stay_data(db),
        "draft_payload": None,
        "draft_kots": [],
        "prefill_invoice_number": None,
        "submission_key": secrets.token_urlsafe(32),
    }


def _occupied_stay_data(db: Session) -> dict[str, dict]:
    """Folio data for every room with an active stay, keyed by room id (str).

    Lets the billing workspace bill occupied rooms and preload a stay's
    charges (dishes, services, extra nights) until checkout.
    """
    _auto_extend_overdue_stays(db)
    data: dict[str, dict] = {}
    stays = db.scalars(select(Stay).where(Stay.status == "checked_in")).all()
    for stay in stays:
        room = db.get(Room, stay.room_id)
        if room is None:
            continue
        try:
            folio = _stay_folio(db, stay)
        except HTTPException:
            continue
        guest = db.get(Guest, stay.guest_id) if stay.guest_id else None
        items = []
        for index, line in enumerate(folio["lines"]):
            description = str(line.description)
            items.append({
                "key": f"stay_{stay.id}_{index}",
                "room_id": room.id if line.category == "room" else None,
                "description": description,
                "short": (f"{room.number} · {room.type}" if line.category == "room"
                          else description[:30]),
                "quantity": float(line.qty),
                "rate": float(line.unit_price),
                "discount": 0,
                "taxable": bool(line.taxable),
                "category": line.category,
            })
        data[str(room.id)] = {
            "guest_id": stay.guest_id if stay.guest_id else (guest.id if guest else None),
            "guest_name": (stay.guest_name or (guest.name if guest else "")) or "Walk-in guest",
            "guest_phone": (guest.phone if guest else "") or "",
            "guest_email": (guest.email if guest else "") or "",
            "guest_address": (guest.address if guest else "") or "",
            "guest_pan": (guest.pan_vat_number if guest else "") or "",
            "nights": int(folio["nights"]),
            "total": float(folio["totals"].total),
            "invoice_number": stay.invoice_number or "",
            "check_in": (local_datetime(stay.check_in, "%Y-%m-%dT%H:%M") or ""),
            "check_out": (local_datetime(stay.expected_checkout or stay.check_out, "%Y-%m-%dT%H:%M") or ""),
            "items": items,
        }
    return data


def _billing_room_prefill(db: Session, room_id: int) -> dict | None:
    """Initial billing-workspace payload when a room is opened for billing
    directly (e.g. double-clicked on the room board)."""
    room = db.get(Room, room_id)
    if room is None or not room.active:
        return None
    stay = db.scalar(
        select(Stay).where(Stay.room_id == room.id, Stay.status == "checked_in")
    )
    if stay is not None:
        folio = _stay_folio(db, stay)
        guest = db.get(Guest, stay.guest_id) if stay.guest_id else None
        items = []
        for index, line in enumerate(folio["lines"]):
            description = str(line.description)
            items.append({
                "key": f"stay_{stay.id}_{index}",
                "room_id": room.id if line.category == "room" else None,
                "description": description,
                "short": (f"{room.number} · {room.type}" if line.category == "room"
                          else description[:30]),
                "quantity": float(line.qty),
                "rate": float(line.unit_price),
                "discount": 0,
                "taxable": bool(line.taxable),
                "category": line.category,
            })
        return {
            "invoice_id": None,
            "guest_id": stay.guest_id if stay.guest_id else (guest.id if guest else None),
            "guest_name": (stay.guest_name or (guest.name if guest else "")) or "Walk-in guest",
            "guest_phone": (guest.phone if guest else "") or "",
            "guest_email": (guest.email if guest else "") or "",
            "guest_address": (guest.address if guest else "") or "",
            "guest_pan": (guest.pan_vat_number if guest else "") or "",
            "customer_type": "individual",
            "nights": int(folio["nights"]),
            "check_in": local_datetime(stay.check_in, "%Y-%m-%dT%H:%M"),
            "check_out": local_datetime(stay.expected_checkout or stay.check_out, "%Y-%m-%dT%H:%M"),
            "items": items,
        }
    return {
        "invoice_id": None,
        "guest_id": None,
        "guest_name": "",
        "guest_phone": "",
        "guest_email": "",
        "guest_address": "",
        "guest_pan": "",
        "customer_type": "individual",
        "nights": 1,
        "check_in": "",
        "check_out": "",
        "items": [{
            "key": f"room_{room.id}",
            "room_id": room.id,
            "description": f"Room {room.number} - {room.type}",
            "short": f"{room.number} · {room.type}",
            "quantity": 1,
            "rate": float(room.nightly_rate),
            "discount": 0,
            "taxable": True,
            "category": "room",
        }],
    }


def _billing_settings(db: Session) -> dict[str, str]:
    values = dict(DEFAULT_SETTINGS)
    values.update({
        row.key: row.value
        for row in db.scalars(select(HotelSetting)).all()
    })
    return values


def _payment_methods(db: Session) -> list[str]:
    configured = db.get(HotelSetting, "payment_methods")
    if configured is None:
        return list(PAYMENT_METHODS)
    methods = list(dict.fromkeys(
        value.strip()
        for value in configured.value.split(",")
        if value.strip()
    ))
    return methods or list(PAYMENT_METHODS)


def _normalize_payment_methods(value: str) -> str:
    if len(value) > 500:
        raise ValueError("Payment methods must be 500 characters or fewer.")
    methods = [method.strip() for method in value.split(",")]
    if not methods or any(not method for method in methods):
        raise ValueError("Enter payment methods separated by commas without empty entries.")
    if any(len(method) > 40 or method.casefold() == "all" for method in methods):
        raise ValueError("Each payment method must be 40 characters or fewer; 'All' is reserved.")
    normalized = [method.casefold() for method in methods]
    if len(normalized) != len(set(normalized)):
        raise ValueError("Payment method names must be unique.")
    return ", ".join(methods)


def _printer_config(settings: dict[str, str]) -> dict[str, object]:
    paper = settings.get("printer_paper_size", "A4")
    if paper not in {"A4", "80", "58"}:
        paper = "A4"
    margins = {"narrow": 8, "normal": 12, "wide": 18}
    margin = margins.get(settings.get("printer_margins", "normal"), 12)
    try:
        copies = int(settings.get("printer_copies", "1"))
    except ValueError:
        copies = 1
    copies = max(1, min(5, copies))

    def enabled(key: str) -> bool:
        return settings.get(key, "1").strip().lower() not in {"0", "false", "no", "off"}

    workflow = settings.get("printer_default_workflow", "preview")
    if workflow not in {"preview", "direct"}:
        workflow = "preview"
    return {
        "paper": paper,
        "margin_mm": margin,
        "copies": copies,
        "workflow": workflow,
        "show_logo": enabled("printer_show_logo"),
        "show_header": enabled("printer_header"),
        "show_footer": enabled("printer_footer"),
        "show_contact": enabled("printer_contact_details"),
        "show_tax": enabled("printer_tax_details"),
    }


def _receipt_printer_config(settings: dict[str, str]) -> dict[str, object]:
    config = _printer_config(settings)
    if config["paper"] == "A4":
        config["paper"] = "80"
    config["margin_mm"] = 4
    config["copies"] = 1
    return config


def _printer_logo_source(settings: dict[str, str], *, for_pdf: bool = False) -> str:
    logo_path = settings.get("logo_path", "").strip() or "/static/aratilogo.webp"
    if not logo_path.startswith("/static/") or ".." in logo_path.split("/"):
        return ""
    static_root = (ROOT / "static").resolve()
    logo_file = (static_root / logo_path.removeprefix("/static/")).resolve()
    if not logo_file.is_relative_to(static_root) or not logo_file.is_file():
        return ""
    return logo_file.as_uri() if for_pdf else logo_path


def _next_billing_number(db: Session) -> str:
    bill_prefix = _billing_settings(db).get("bill_prefix", "ARH").strip().rstrip("-") or "ARH"
    prefix = f"{bill_prefix}-{local_now():%Y%m%d}-"
    count = db.scalar(select(func.count(Invoice.id)).where(Invoice.invoice_number.like(f"{prefix}%"))) or 0
    while True:
        count += 1
        candidate = f"{prefix}{count:04d}"
        if not db.scalar(select(Invoice.id).where(Invoice.invoice_number == candidate)):
            return candidate


def _next_kot_number(db: Session) -> str:
    prefix = f"KOT-{local_now():%Y%m%d}-"
    count = db.scalar(select(func.count(Kot.id)).where(Kot.kot_number.like(f"{prefix}%"))) or 0
    while True:
        count += 1
        candidate = f"{prefix}{count:04d}"
        if not db.scalar(select(Kot.id).where(Kot.kot_number == candidate)):
            return candidate


KOT_STATUSES = ("new", "preparing", "ready", "served")
KOT_STATUS_LABELS = {
    "new": "New",
    "preparing": "Preparing",
    "ready": "Ready",
    "served": "Served",
    "saved": "New",
    "open": "New",
    "cancelled": "Cancelled",
}
KOT_OPEN_STATUSES = ("new", "preparing", "ready", "saved", "open")
_KOT_NEXT_STATUS = {"new": "preparing", "saved": "preparing", "open": "preparing",
                    "preparing": "ready", "ready": "served", "served": None}


def _kot_status(value: str | None) -> str:
    """Map legacy KOT states onto the kitchen workflow."""
    return "new" if not value or value in {"saved", "open"} else value


def _kot_status_label(value: str | None) -> str:
    return KOT_STATUS_LABELS.get(value or "", (value or "New").replace("_", " ").title())


def _kot_next_status(value: str | None) -> str | None:
    return _KOT_NEXT_STATUS.get(_kot_status(value))


def _kot_can_transition(current: str | None, target: str) -> bool:
    if target not in KOT_STATUSES:
        return False
    return target == _KOT_NEXT_STATUS.get(_kot_status(current))


def _kot_items(kot: Kot) -> list[dict]:
    try:
        data = json.loads(kot.items or "[]")
    except (TypeError, ValueError):
        return []
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def _staff_name(user: User | None) -> str:
    return (user.full_name or user.username).strip() if user else ""


def _kot_issuer_name(kot: Kot) -> str:
    return kot.issued_by_name or _staff_name(kot.issued_by) or "Unknown staff"


def _kot_cut_name(kot: Kot) -> str:
    return _staff_name(kot.cut_by)


def _kot_dict(kot: Kot) -> dict:
    next_status = _kot_next_status(kot.status)
    return {
        "id": kot.id,
        "kot_number": kot.kot_number,
        "invoice_id": kot.invoice_id,
        "room_id": kot.room_id,
        "room_number": kot.room_number,
        "table_number": kot.table_number,
        "guest_id": kot.guest_id,
        "guest_name": kot.guest_name or (kot.guest.full_name or kot.guest.name if kot.guest else "") or "Walk-in guest",
        "issued_by_name": _kot_issuer_name(kot),
        "cut_by_name": _kot_cut_name(kot),
        "cut_at": local_datetime(kot.cut_at, "%Y-%m-%d %H:%M") if kot.cut_at else "",
        "items": _kot_items(kot),
        "total": float(kot.total or 0),
        "status": _kot_status(kot.status),
        "status_label": _kot_status_label(kot.status),
        "next_status": next_status,
        "next_status_label": _kot_status_label(next_status) if next_status else "",
        "notes": kot.notes or "",
        "date": local_datetime(kot.created_at, "%Y-%m-%d %H:%M") if kot.created_at else "",
        "business_date": kot.business_date,
    }


def _clean_kot_items(raw) -> list[dict]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("Add at least one restaurant item to this KOT.")
    if len(raw) > 200:
        raise ValueError("A KOT can hold at most 200 items.")
    cleaned = []
    for index, row in enumerate(raw, start=1):
        if not isinstance(row, dict):
            raise ValueError("Invalid KOT item.")
        particular = str(row.get("particular") or row.get("description") or "").strip()[:160]
        if not particular:
            raise ValueError("Each KOT item needs a particular.")
        try:
            qty = Decimal(str(row.get("qty", row.get("quantity", 1))))
            rate = Decimal(str(row.get("rate", 0)))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError("KOT quantities and rates must be valid numbers.") from exc
        _finite(qty, "KOT quantity")
        _finite(rate, "KOT rate")
        if qty <= 0 or qty > MAX_QUANTITY_INPUT:
            raise ValueError(f"KOT quantity must be between 0 and {MAX_QUANTITY_INPUT}.")
        if rate < 0 or rate > MAX_MONEY_INPUT:
            raise ValueError(f"KOT rate must be between 0 and {MAX_MONEY_INPUT}.")
        amount = (qty * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        catalog_id = None
        raw_catalog_id = str(row.get("catalog_id") or "").strip()
        if raw_catalog_id.isdigit():
            catalog_id = int(raw_catalog_id)
        category = str(row.get("category") or "food").strip().lower()[:30] or "food"
        cleaned.append({
            "sn": index,
            "particular": particular,
            "qty": float(qty),
            "rate": float(rate),
            "amount": float(amount),
            "key": str(row.get("key", ""))[:80],
            "catalog_id": catalog_id,
            "category": category,
            "menu_group": str(row.get("menu_group") or "").strip()[:80],
            "unit": str(row.get("unit") or "pcs").strip()[:30] or "pcs",
            "taxable": bool(row.get("taxable", True)),
        })
    return cleaned


def _kot_guest(db: Session, guest_id) -> Guest | None:
    raw = str(guest_id or "").strip()
    if not raw.isdigit():
        return None
    return db.get(Guest, int(raw))


@app.post("/billing/create/walkin")
async def billing_create_walkin(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))

    guest = guest_service.get_or_create_guest(
        db,
        name=_form_text(form, "guest_name") or _form_text(form, "name"),
        phone=_form_text(form, "guest_phone") or _form_text(form, "phone"),
        email=_form_text(form, "guest_email") or _form_text(form, "email"),
        address=_form_text(form, "guest_address") or _form_text(form, "address"),
        pan_vat=_form_text(form, "guest_pan") or _form_text(form, "pan_vat"),
        customer_type=_form_text(form, "customer_type", "individual") or "individual",
    )

    settings = _billing_settings(db)
    draft = invoice_service.get_or_create_draft_invoice(
        db,
        guest_id=guest.id,
        stay_id=None,
        room_id=None,
        user_id=user.id,
        settings=settings,
    )
    draft.guest_name = guest.full_name or guest.name or draft.guest_name
    draft.guest_phone = guest.phone or draft.guest_phone
    draft.guest_address = guest.address or draft.guest_address
    draft.guest_pan = guest.pan_vat_number or draft.guest_pan
    draft.customer_type = guest.customer_type or draft.customer_type
    db.commit()
    return RedirectResponse(toast_url(f"/billing/create?draft_id={draft.id}", "Walk-in guest added.", "success"), status_code=303)


@app.get("/billing/create", response_class=HTMLResponse)
@app.get("/billing/new", response_class=HTMLResponse, include_in_schema=False)
def new_invoice_page(
    request: Request, draft_id: int | None = None, room_id: int | None = None,
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    page_data = _billing_page_data(db)
    draft = None
    # When another room from the same shared reservation is opened, resume
    # that guest's existing draft instead of starting a second receipt.
    if draft_id is None and room_id is not None:
        active_room_stay = db.scalar(select(Stay).where(
            Stay.room_id == room_id, Stay.status == "checked_in"
        ))
        if active_room_stay and active_room_stay.guest_id:
            group_room_ids = {room_id}
            if active_room_stay.reservation_id:
                active_reservation = db.get(Reservation, active_room_stay.reservation_id)
                if active_reservation and active_reservation.booking_group_id:
                    group_room_ids.update(db.scalars(select(Reservation.room_id).where(
                        Reservation.booking_group_id == active_reservation.booking_group_id
                    )).all())
            matching_drafts = db.scalars(
                select(Invoice).options(selectinload(Invoice.items)).where(
                    Invoice.status == "draft",
                    Invoice.guest_id == active_room_stay.guest_id,
                    Invoice.room_id.in_(group_room_ids),
                ).order_by(Invoice.id.desc())
            ).all()
            if matching_drafts:
                draft_id = matching_drafts[0].id
    if draft_id is not None:
        draft = db.scalar(
            select(Invoice)
            .options(selectinload(Invoice.guest), selectinload(Invoice.room),
                     selectinload(Invoice.items))
            .where(Invoice.id == draft_id, Invoice.status == "draft")
        )
        if draft is None:
            raise HTTPException(404, "Draft receipt not found.")
        _draft_access(draft, user, db=db, room_ids=[room_id] if room_id is not None else [])
        page_data["invoice_number"] = draft.invoice_number
        room_ids_by_line = {
            f"Room {room.number} - {room.type}": room.id
            for room in page_data["rooms"]
        }
        page_data["draft_kots"] = [
            _kot_dict(kot) for kot in db.scalars(
                select(Kot).where(Kot.invoice_id == draft.id).order_by(Kot.id)
            ).all()
        ]
        page_data["draft_payload"] = {
            "id": draft.id,
            "guest_id": draft.guest_id,
            "guest_name": draft.guest_name or draft.guest.name,
            "guest_phone": draft.guest_phone or draft.guest.phone,
            "guest_email": draft.guest.email,
            "guest_address": draft.guest_address or draft.guest.address,
            "guest_pan": draft.guest_pan or draft.guest.pan_vat_number,
            "invoice_type": draft.invoice_type,
            "invoice_date": local_datetime(draft.issue_date, "%Y-%m-%d"),
            "language": draft.language,
            "copy_type": draft.copy_type,
            "payment_terms": draft.payment_terms,
            "check_in": local_datetime(draft.check_in, "%Y-%m-%dT%H:%M") if draft.check_in else "",
            "check_out": local_datetime(draft.check_out, "%Y-%m-%dT%H:%M") if draft.check_out else "",
            "nights": draft.nights,
            "notes": draft.notes,
            "discount_amount": str(draft.discount_amount),
            "paid_amount": str(draft.paid_amount),
            "customer_type": draft.customer_type,
            "payment_method": draft.payment_method,
            "items": [
                {
                    "key": f"draft_{item.id}",
                    # Older invoices only stored their first room on the
                    # invoice header. Recover every room line when reopening
                    # a draft so subsequent saves keep all stays linked.
                    "room_id": (
                        room_ids_by_line.get(item.description, draft.room_id)
                        if item.description.startswith("Room ") else None
                    ),
                    "description": item.description,
                    "short": item.description,
                    "quantity": float(item.quantity),
                    "rate": float(item.rate),
                    "discount": float(item.discount_amount),
                    "taxable": item.taxable,
                    "category": item.category,
                    "kot_id": item.kot_id,
                }
                for item in draft.items
            ],
        }
        if room_id is not None:
            selected_room = db.get(Room, room_id)
            selected_stay = db.scalar(select(Stay).where(
                Stay.room_id == room_id, Stay.status == "checked_in"
            ))
            already_in_draft = any(
                item.get("room_id") == room_id
                for item in page_data["draft_payload"]["items"]
            )
            if selected_room and selected_stay and not already_in_draft:
                nights_for_room = max(1, int(selected_stay.nights or draft.nights or 1))
                nightly_rate = selected_stay.rate_per_night or selected_stay.nightly_rate or selected_room.nightly_rate
                page_data["draft_payload"]["items"].append({
                    "key": f"room_{selected_room.id}_shared_draft",
                    "room_id": selected_room.id,
                    "description": f"Room {selected_room.number} - {selected_room.type}",
                    "short": f"Room {selected_room.number} - {selected_room.type}",
                    "quantity": nights_for_room,
                    "rate": float(nightly_rate or 0),
                    "discount": 0,
                    "taxable": True,
                    "category": "room",
                    "kot_id": None,
                })
            page_data["toast_message"] = f"Resumed shared draft {draft.invoice_number} for this guest."
            page_data["toast_type"] = "info"
    elif room_id is not None:
        # Room opened straight from the board: preload its stay folio (room nights + dishes/services).
        # stay folio (room nights + dishes/services) so nothing is lost
        # before checkout.
        prefill = _billing_room_prefill(db, room_id)
        if prefill is not None:
            stay = db.scalar(
                select(Stay).where(Stay.room_id == room_id, Stay.status == "checked_in")
            )
            stay_invoice = None
            if stay and stay.invoice_number:
                # A room with an already-invoiced stay: prefill the billing page
                # with the existing invoice so the user can add charges to it.
                stay_invoice = stay.invoice_number
                page_data["prefill_invoice_number"] = stay_invoice
                page_data["draft_payload"] = None
                # Load the existing invoice items so they can be continued
                existing_invoice = _invoice_linked_to_stay(db, stay)
                if existing_invoice is not None:
                    existing_invoice = db.scalar(
                        select(Invoice).options(selectinload(Invoice.items)).where(Invoice.id == existing_invoice.id)
                    )
                    page_data["prefill_invoice_id"] = existing_invoice.id if existing_invoice else None
                if existing_invoice and existing_invoice.items:
                    page_data["existing_invoice_items"] = [
                        {
                            "key": f"existing_{item.id}",
                            "room_id": next((candidate.id for candidate in page_data["rooms"]
                                             if item.description.startswith(f"Room {candidate.number}")),
                                            existing_invoice.room_id if item.description.startswith("Room ") else None),
                            "description": item.description,
                            "short": item.description,
                            "quantity": float(item.quantity),
                            "rate": float(item.rate),
                            "discount": float(item.discount_amount),
                            "taxable": item.taxable,
                            "category": item.category,
                            "kot_id": item.kot_id,
                        }
                        for item in existing_invoice.items
                    ]
                else:
                    page_data["existing_invoice_items"] = []
                page_data["toast_message"] = f"Room already has invoice {stay_invoice}. Adding charges to that invoice."
                page_data["toast_type"] = "info"
            else:
                # No existing invoice for this stay: create a new draft with room prefill
                page_data["prefill_invoice_number"] = ""
                page_data["draft_payload"] = prefill
                page_data["already_invoiced"] = False

    else:
        page_data["draft_payload"] = None
    return render(request, "new_invoice.html", db, page_data)


@app.post("/billing/create/items/add")
async def billing_add_item(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    kind = str(form.get("kind", ""))
    key = secrets.token_urlsafe(8)
    try:
        quantity = float(form.get("quantity", 1) or 1)
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, "Enter a valid item quantity.") from exc
    if quantity <= 0 or quantity > 365:
        raise HTTPException(422, "Enter a valid item quantity.")
    if kind == "room":
        try:
            room_id = int(str(form.get("room_id", "0")))
        except ValueError as exc:
            raise HTTPException(422, "Select a valid room.") from exc
        room = db.get(Room, room_id)
        if not room:
            raise HTTPException(404, "Room not found. Refresh the room list.")
        item = {"key": key, "room_id": room.id, "description": f"Room {room.number} - {room.type}",
                "short": f"{room.number} · {room.type}", "quantity": quantity,
                "rate": float(room.nightly_rate), "discount": 0}
    elif kind == "catalog":
        try:
            catalog_id = int(str(form.get("catalog_id", "0")))
        except ValueError as exc:
            raise HTTPException(422, "Select a valid catalog item.") from exc
        catalog_item = db.get(CatalogItem, catalog_id)
        if not catalog_item or not catalog_item.active:
            raise HTTPException(404, "Item not found. Refresh the catalog.")
        item = {"key": key, "catalog_id": catalog_item.id, "description": catalog_item.name,
                "short": catalog_item.name, "quantity": quantity,
                "rate": float(catalog_item.rate), "discount": 0}
    elif kind == "custom":
        item = {"key": key, "description": "Custom item", "short": "Custom item",
                "quantity": 1, "rate": 0, "discount": 0}
    else:
        raise HTTPException(422, "Invalid item type.")
    return Response(status_code=204, headers={"HX-Trigger": json.dumps({"billing-item-added": item})})


@app.post("/billing/create/items/remove")
async def billing_remove_item(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    key = str(form.get("key", ""))
    return Response(status_code=204, headers={"HX-Trigger": json.dumps({"billing-item-removed": {"key": key}})})


@app.post("/billing/create/preview", response_class=HTMLResponse)
async def billing_preview_refresh(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    return Response(status_code=204, headers={"HX-Trigger": "billing-preview-refresh"})


@app.post("/billing/create")
async def create_invoice(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    invoice = None
    submission_key = str(form.get("submission_key", "")).strip()[:100]
    action = str(form.get("action", "issue"))
    try:
        check_csrf(request, str(form.get("csrf_token", "")))
        rows = json.loads(str(form.get("line_items", "[]")))
        if not isinstance(rows, list) or not rows:
            raise ValueError("Add at least one room, restaurant item, or service before creating the receipt.")
        name = str(form.get("guest_name", "Walk-in guest")).strip()[:160] or "Walk-in guest"
        guest_id = str(form.get("guest_id", "")).strip()
        guest = None
        if guest_id:
            if not guest_id.isdigit():
                raise ValueError("Select a valid guest.")
            guest = db.get(Guest, int(guest_id))
            if guest is None:
                raise ValueError("The selected guest no longer exists. Refresh and try again.")

        check_in_raw, check_out_raw = str(form.get("check_in", "")), str(form.get("check_out", ""))
        check_in_local = datetime.fromisoformat(check_in_raw) if check_in_raw else local_now().replace(tzinfo=None)
        check_out_local = datetime.fromisoformat(check_out_raw) if check_out_raw else check_in_local + timedelta(days=1)
        if check_out_local <= check_in_local:
            raise ValueError("Check-out must be after check-in.")
        check_in = check_in_local.replace(tzinfo=BUSINESS_TZ).astimezone(timezone.utc).replace(tzinfo=None)
        check_out = check_out_local.replace(tzinfo=BUSINESS_TZ).astimezone(timezone.utc).replace(tzinfo=None)
        nights = max(1, (check_out_local.date() - check_in_local.date()).days)
        room_ids = []
        parsed = []
        lines = []
        row_keys = []
        row_kot_ids = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid receipt item.")
            description = str(row.get("description", "")).strip()[:240]
            try:
                quantity = Decimal(str(row.get("quantity", 1)))
                rate = Decimal(str(row.get("rate", 0)))
                discount = Decimal(str(row.get("discount", 0)))
            except (InvalidOperation, ValueError, TypeError):
                raise ValueError("Quantities, rates, and discounts must be valid numbers.")
            _finite(quantity, "Quantity")
            _finite(rate, "Rate")
            _finite(discount, "Discount")
            if quantity <= 0 or quantity > MAX_QUANTITY_INPUT:
                raise ValueError(f"Quantity must be between 0 and {MAX_QUANTITY_INPUT}.")
            if rate < 0 or rate > MAX_MONEY_INPUT:
                raise ValueError(f"Rate must be between 0 and {MAX_MONEY_INPUT}.")
            if discount < 0 or discount > MAX_MONEY_INPUT:
                raise ValueError(f"Discount must be between 0 and {MAX_MONEY_INPUT}.")
            if not description:
                raise ValueError("Each item needs a description.")
            base = (quantity * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if discount > base:
                raise ValueError(f"Discount for '{description}' cannot exceed its line amount ({base}).")
            raw_room = row.get("room_id")
            try:
                room_id = int(raw_room) if raw_room else None
            except (TypeError, ValueError) as exc:
                raise ValueError("Select a valid room.") from exc
            if room_id and room_id not in room_ids:
                room_ids.append(room_id)
            taxable = str(row.get("taxable", "true")).lower() not in {"false", "0", "off"}
            category = str(row.get("category", "food"))[:30]
            line = Line(
                description=description, qty=float(quantity), unit_price=float(rate),
                taxable=taxable, category=category, discount=float(discount),
            )
            lines.append(line)
            parsed.append((line, room_id))
            row_keys.append(str(row.get("key", ""))[:80])
            raw_kot_id = str(row.get("kot_id", "") or "").strip()
            row_kot_ids.append(int(raw_kot_id) if raw_kot_id.isdigit() else None)
        for room_id in room_ids:
            room = db.get(Room, room_id)
            if room is None:
                raise ValueError("One of the selected rooms no longer exists. Refresh and try again.")
            if not room.active:
                raise ValueError(f"Room {room.number} is archived and cannot be billed.")
            if room.status not in {"available", "occupied"}:
                raise ValueError(
                    f"Room {room.number} is not available for billing right now "
                    f"(status: {room.status.replace('_', ' ')})."
                )
            active_stay = db.scalar(select(Stay).where(
                Stay.room_id == room.id, Stay.status == "checked_in"
            ))
            if room.status == "available" and active_stay is not None:
                raise ValueError(
                    f"Room {room.number} has an active check-in but is marked available. "
                    "Refresh the room board and resolve the room status before billing."
                )
            if room.status == "occupied" and active_stay is None:
                raise ValueError(
                    f"Room {room.number} is marked occupied but has no active stay. "
                    "Use the room check-in workflow before billing."
                )
            if room.status == "available":
                overlapping_reservation = db.scalar(select(Reservation.id).where(
                    Reservation.room_id == room.id,
                    Reservation.status == "confirmed",
                    Reservation.check_in < check_out,
                    Reservation.check_out > check_in,
                ).limit(1))
                if overlapping_reservation is not None:
                    raise ValueError(
                        f"Room {room.number} has a confirmed reservation overlapping "
                        "the selected stay dates. Check in through the room check-in workflow first."
                    )
        invoice_date_val = str(form.get("invoice_date", local_now().date().isoformat()))
        try:
            invoice_date = datetime.fromisoformat(invoice_date_val)
        except ValueError as exc:
            raise ValueError("Enter a valid receipt date.") from exc
        invoice_date_utc = datetime.combine(invoice_date.date(), time.min, BUSINESS_TZ).astimezone(timezone.utc).replace(tzinfo=None)
        action = str(form.get("action", "issue"))
        if action not in {"draft", "issue", "print", "pdf", "preview"}:
            raise ValueError("Choose a valid receipt action.")
        if submission_key and action != "preview":
            existing_submission = db.scalar(select(Invoice).where(
                Invoice.submission_key == submission_key,
            ))
            if existing_submission is not None:
                if action == "print":
                    target = f"/billing/invoices/{existing_submission.id}/receipt"
                elif action == "pdf":
                    target = f"/billing/invoices/{existing_submission.id}/pdf"
                else:
                    target = f"/invoices?q={existing_submission.invoice_number}"
                return RedirectResponse(toast_url(
                    target,
                    f"Receipt {existing_submission.invoice_number} was already saved; no duplicate was created.",
                    "info",
                ), status_code=303)
        try:
            kot_pages_raw = json.loads(str(form.get("kots_data_json", "[]") or "[]"))
        except (TypeError, ValueError):
            kot_pages_raw = []
        if not isinstance(kot_pages_raw, list):
            raise ValueError("Invalid KOT data.")
        if len(kot_pages_raw) > 50:
            raise ValueError("Too many KOT pages on one receipt.")
        kot_pages = []
        for page in kot_pages_raw:
            if not isinstance(page, dict):
                continue
            raw_kot_items = page.get("items")
            if not isinstance(raw_kot_items, list) or not raw_kot_items:
                continue
            kot_pages.append({
                "table_number": str(page.get("tableNo") or page.get("table_number") or "").strip()[:40],
                "guest_id": str(page.get("guestId") or page.get("guest_id") or "").strip(),
                "guest_name": str(page.get("guestName") or page.get("guest_name") or "").strip()[:160],
                "items": _clean_kot_items(raw_kot_items),
            })
        invoice_type = str(form.get("invoice_type", "Tax Invoice"))
        if invoice_type not in {"Tax Invoice", "Bill of Supply", "Proforma"}:
            raise ValueError("Choose Tax Invoice, Bill of Supply, or Proforma.")
        bill_type = "supply" if invoice_type == "Bill of Supply" else "tax"
        settings = _billing_settings(db)
        language = str(form.get("language", "Nepali" if settings.get("invoice_language") == "ne" else "English"))
        copy_type = str(form.get("copy_type", settings.get("invoice_copy", "Customer Copy")))
        payment_terms = str(form.get("payment_terms", settings.get("payment_terms", "Payment due on presentation.")))
        notes = str(form.get("notes", "")).strip()[:2000]
        try:
            service_charge_rate = Decimal(settings.get("service_charge_rate", "10"))
            vat_rate = Decimal(settings.get("vat_rate", "13"))
            discount_value = Decimal(str(form.get("discount_value", "0") or "0"))
            paid_value = Decimal(str(form.get("amount_paid", "0") or "0"))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Billing rates and discounts must be valid numbers.") from exc
        _bounded_money(service_charge_rate, "Service charge rate", Decimal("100"))
        _bounded_money(vat_rate, "VAT rate", Decimal("100"))
        _bounded_money(discount_value, "Discount")
        _bounded_money(paid_value, "Amount received")
        discount_kind = str(form.get("discount_kind", "amount"))
        if discount_kind not in {"amount", "percent"}:
            raise ValueError("Choose a valid discount type.")
        payment_method = str(form.get("payment_method", "Cash"))
        if payment_method not in _payment_methods(db):
            raise ValueError("Choose a valid payment method.")
        subtotal = sum((Decimal(str(line.total)) for line in lines), Decimal("0.00"))
        overall_discount = Decimal(str(discount_from_input(
            float(subtotal), discount_kind, float(discount_value)
        )))
        totals = compute_totals(
            lines,
            discount=float(overall_discount),
            service_charge_rate=float(service_charge_rate),
            vat_rate=float(vat_rate),
            paid=float(paid_value),
            bill_type=bill_type,
        )
        if paid_value > Decimal(str(totals.total)):
            raise ValueError("Amount received cannot exceed the receipt total.")
        guest_name = name
        preview_guest = Guest(
            name=guest_name,
            phone=str(form.get("guest_phone", "")).strip()[:40],
            email=str(form.get("guest_email", "")).strip()[:180],
            address=str(form.get("guest_address", "")).strip()[:240],
            pan_vat_number=str(form.get("guest_pan", "")).strip()[:80],
        )
        draft_id = str(form.get("invoice_id", "")).strip()
        existing_draft = None
        if draft_id:
            if not draft_id.isdigit():
                raise ValueError("Invalid draft receipt.")
            existing_draft = db.scalar(
                select(Invoice).where(Invoice.id == int(draft_id), Invoice.status == "draft")
            )
            if existing_draft is None:
                raise ValueError("This receipt is no longer a draft. Refresh and try again.")
            _draft_access(existing_draft, user, db=db, room_ids=room_ids)
            if guest is None or existing_draft.guest_id != guest.id:
                raise ValueError(
                    "This draft belongs to a different guest. Reopen the original guest's draft "
                    "or start a new receipt."
                )

        # In-memory preview mode: renders printable preview without creating duplicate DB records
        if action == "preview":
            preview_inv = Invoice(
                id=0,
                invoice_number=_next_billing_number(db),
                guest=preview_guest,
                room=db.get(Room, room_ids[0]) if room_ids else None,
                issue_date=invoice_date_utc,
                discount_amount=Decimal(str(totals.discount)),
                vat_amount=Decimal(str(totals.vat)),
                total=Decimal(str(totals.total)),
                paid_amount=Decimal(str(totals.paid)),
                subtotal=Decimal(str(totals.subtotal)),
                check_in=check_in,
                check_out=check_out,
                nights=nights,
                balance=Decimal(str(totals.balance)),
                status="draft",
                invoice_type=invoice_type,
                payment_method=payment_method,
                language=language,
                copy_type=copy_type,
                payment_terms=payment_terms,
                notes=notes,
                bill_type=bill_type,
                item_discount=Decimal(str(totals.item_discount)),
                net_subtotal=Decimal(str(totals.net_subtotal)),
                taxable_net=Decimal(str(totals.taxable_net)),
                service_charge_rate=Decimal(str(totals.service_charge_rate)),
                service_charge=Decimal(str(totals.service_charge)),
                vat_rate=Decimal(str(totals.vat_rate)),
            )
            for line, _room_id in parsed:
                line_total = Decimal(str(line.total))
                line_discount = Decimal(str(line.discount))
                vat = Decimal(str(compute_totals(
                    [line], service_charge_rate=0, vat_rate=float(vat_rate),
                    bill_type=bill_type,
                ).vat))
                preview_inv.items.append(InvoiceItem(
                    description=line.description, quantity=line.qty, rate=line.unit_price,
                    discount_amount=line_discount, vat_amount=vat,
                    amount=line_total - line_discount + vat, taxable=line.taxable,
                    category=line.category,
                ))
            return render(request, "print_invoice.html", db, {
                "invoice": preview_inv, "auto_print": False, "is_preview": True,
                "hotel_settings": settings,
                "printer_config": _printer_config(settings),
                "printer_logo_src": _printer_logo_source(settings),
            })

        if guest is None:
            guest = Guest(name=guest_name,
                          created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None))
            db.add(guest)
            db.flush()
        guest.name = guest_name
        guest_phone_value = str(form.get("guest_phone", "")).strip()[:40]
        guest.phone = guest_phone_value or None
        guest.email = str(form.get("guest_email", "")).strip()[:180]
        guest.address = str(form.get("guest_address", "")).strip()[:240]
        guest.pan_vat_number = str(form.get("guest_pan", "")).strip()[:80]

        # A room selected in billing represents a check-in for this guest,
        # including when the receipt is saved as a draft.  Drafts keep the
        # stay open without assigning an invoice number, so the room remains
        # editable and can be issued later from the same draft.
        stay_rows = []
        for room_id in room_ids:
            room = db.get(Room, room_id)
            if room:
                if room.status == "available":
                    stay = Stay(
                        room_id=room.id,
                        guest_id=guest.id,
                        check_in=check_in,
                        check_out=None,
                        expected_checkout=check_out,
                        nights=nights,
                        nightly_rate=room.nightly_rate,
                        rate_per_night=room.nightly_rate,
                        status="checked_in",
                        room_number=room.number,
                        guest_name=guest.full_name or guest.name,
                        guest_phone=guest.phone or "",
                        guest_email=guest.email or "",
                        guest_address=guest.address or "",
                        guest_pan=guest.pan_vat_number or "",
                        business_date=_business_date(check_in).isoformat(),
                        created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None),
                        updated_at=local_now().astimezone(timezone.utc).replace(tzinfo=None),
                        user_id=user.id,
                    )
                    room.status = "occupied"
                    db.add(stay)
                    db.flush()
                    stay_rows.append(stay)
                elif room.status == "occupied":
                    existing_stay = db.scalar(select(Stay).where(Stay.room_id == room.id, Stay.status == "checked_in"))
                    if existing_stay and existing_stay.invoice_number:
                        raise ValueError(
                            f"Room {room.number} already has an open invoice "
                            f"({existing_stay.invoice_number}). Complete or settle the "
                            "checkout for that stay instead."
                        )
                    if existing_stay and existing_stay.guest_id != guest.id:
                        raise ValueError(
                            f"Room {room.number} is occupied by another guest. "
                            "Check that guest out or start a new receipt for that stay."
                        )
                    if existing_stay:
                        # Keep an existing draft stay in sync if the guest
                        # changes details before issuing the receipt.
                        # Billing may update the planned departure, but it
                        # must never rewrite the actual check-in/check-out
                        # timestamps of an already active stay.
                        existing_stay.expected_checkout = check_out
                        existing_stay.nights = nights
                        existing_stay.guest_name = guest.full_name or guest.name
                        existing_stay.guest_phone = guest.phone or ""
                        existing_stay.guest_email = guest.email or ""
                        existing_stay.guest_address = guest.address or ""
                        existing_stay.guest_pan = guest.pan_vat_number or ""
                        existing_stay.updated_at = local_now().astimezone(timezone.utc).replace(tzinfo=None)
                        stay_rows.append(existing_stay)

        invoice = existing_draft or Invoice(invoice_number=_next_billing_number(db))
        invoice.guest = guest
        invoice.room_id = room_ids[0] if room_ids else None
        invoice.stay_id = stay_rows[0].id if stay_rows else None
        invoice.issue_date = invoice_date_utc
        invoice.discount_amount = Decimal(str(totals.discount))
        invoice.item_discount = Decimal(str(totals.item_discount))
        invoice.net_subtotal = Decimal(str(totals.net_subtotal))
        invoice.taxable_net = Decimal(str(totals.taxable_net))
        invoice.service_charge_rate = Decimal(str(totals.service_charge_rate))
        invoice.service_charge = Decimal(str(totals.service_charge))
        invoice.vat_rate = Decimal(str(totals.vat_rate))
        invoice.vat_amount = Decimal(str(totals.vat))
        invoice.total = Decimal(str(totals.total))
        invoice.paid_amount = Decimal(str(totals.paid))
        invoice.balance = Decimal(str(totals.balance))
        invoice.subtotal = Decimal(str(totals.subtotal))
        invoice.check_in = check_in
        invoice.check_out = check_out
        invoice.nights = nights
        invoice.bill_date = invoice_date.date().isoformat()
        invoice.guest_name = guest.name
        invoice.guest_phone = guest.phone or ""
        invoice.guest_address = guest.address
        invoice.guest_pan = guest.pan_vat_number
        invoice.room_number = db.get(Room, room_ids[0]).number if room_ids else ""
        invoice.status = (
            "draft" if action == "draft"
            else "paid" if totals.balance == 0
            else "issued"
        )
        invoice.is_draft = action == "draft"
        invoice.invoice_type = invoice_type
        invoice.bill_type = bill_type
        invoice.language = language
        invoice.copy_type = copy_type
        invoice.payment_terms = payment_terms
        invoice.payment_method = payment_method
        invoice.notes = notes
        invoice.customer_type = str(form.get("customer_type", "individual"))
        invoice.prepared_by = user.username
        invoice.received_by = str(form.get("received_by", "")).strip()[:80]
        invoice.user_id = user.id
        if not invoice.submission_key:
            invoice.submission_key = submission_key or None
        invoice.items.clear()
        created_items = []
        for (line, _room_id), row_key, row_kot_id in zip(parsed, row_keys, row_kot_ids):
            line_total = Decimal(str(line.total))
            line_discount = Decimal(str(line.discount))
            line_totals = compute_totals(
                [line], service_charge_rate=0, vat_rate=float(vat_rate),
                bill_type=bill_type,
            )
            line_vat = Decimal(str(line_totals.vat))
            item_row = InvoiceItem(
                description=line.description, quantity=line.qty, rate=line.unit_price,
                discount_amount=line_discount, vat_amount=line_vat,
                amount=line_total - line_discount + line_vat,
                taxable=line.taxable, category=line.category,
                kot_id=row_kot_id,
            )
            invoice.items.append(item_row)
            created_items.append((item_row, row_key, row_kot_id))
        db.add(invoice)
        db.flush()
        for linked_kot_id in {kid for kid in row_kot_ids if kid}:
            linked_kot = db.get(Kot, linked_kot_id)
            if linked_kot is not None and linked_kot.invoice_id is None:
                linked_kot.invoice_id = invoice.id
        for page in kot_pages:
            kot_guest = _kot_guest(db, page["guest_id"]) or guest
            kot = Kot(
                kot_number=_next_kot_number(db),
                invoice_id=invoice.id,
                table_number=page["table_number"],
                guest_id=kot_guest.id if kot_guest else None,
                guest_name=(
                    (kot_guest.full_name or kot_guest.name) if kot_guest
                    else (page["guest_name"] or guest.name)
                ),
                items=json.dumps(page["items"]),
                total=sum((Decimal(str(row["amount"])) for row in page["items"]), Decimal("0.00")),
                status="saved",
                business_date=invoice_date.date().isoformat(),
                created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None),
                user_id=user.id,
            )
            db.add(kot)
            db.flush()
            for kot_row in page["items"]:
                key = kot_row.get("key")
                target = next(
                    (item_row for item_row, item_key, _kid in created_items
                     if key and item_key == key),
                    None,
                )
                if target is None:
                    target = next(
                        (item_row for item_row, _item_key, kid in created_items
                         if kid is None and item_row.category in {"restaurant", "food"}
                         and item_row.description == kot_row["particular"]
                         and float(item_row.quantity) == kot_row["qty"]
                         and float(item_row.rate) == kot_row["rate"]),
                        None,
                    )
                if target is not None and target.kot_id is None:
                    target.kot_id = kot.id
            _audit(db, user, "kot.create", "kot", kot.kot_number,
                   f"{page['table_number'] or 'Walk-in'} · {len(page['items'])} items")
        for stay_row in stay_rows:
            _sync_stay_charges_to_invoice(db, stay_row, invoice)
        if action != "draft":
            # The invoice now carries the stay total; keep the room occupied
            # and let checkout settle this invoice instead of issuing a new one.
            for stay_row in stay_rows:
                stay_row.invoice_number = invoice.invoice_number
                stay_row.room_number = stay_row.room_number or (
                    db.get(Room, stay_row.room_id).number if db.get(Room, stay_row.room_id) else ""
                )
        _audit(db, user, f"invoice.{action}", "invoice", invoice.invoice_number,
               f"{invoice.total} {invoice.invoice_type}, rooms={room_ids or 'none'}")
        if action != "draft" and totals.paid > 0:
            db.add(Payment(
                invoice=invoice,
                amount=Decimal(str(totals.paid)),
                method=payment_method,
                received_by=user.username,
                note="Payment received at receipt issue",
                invoice_number=invoice.invoice_number,
                business_date=invoice_date.date().isoformat(),
                paid_at=invoice_date_utc,
                user_id=user.id,
            ))
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        existing_submission = db.scalar(select(Invoice).where(
            Invoice.submission_key == submission_key,
        )) if submission_key else None
        if existing_submission is not None:
            if action == "print":
                target = f"/billing/invoices/{existing_submission.id}/receipt"
            elif action == "pdf":
                target = f"/billing/invoices/{existing_submission.id}/pdf"
            else:
                target = f"/invoices?q={existing_submission.invoice_number}"
            return RedirectResponse(toast_url(
                target,
                f"Receipt {existing_submission.invoice_number} was already saved; no duplicate was created.",
                "info",
            ), status_code=303)
        page_data = _billing_page_data(db)
        page_data["submission_key"] = submission_key or page_data["submission_key"]
        page_data["error"] = "The receipt could not be saved because another transaction changed the billing data. Please review and try again."
        page_data["server_toast"] = toast_event(page_data["error"], "error")
        return render(request, "new_invoice.html", db, page_data, status_code=409)
    except (ValueError, TypeError, InvalidOperation) as exc:
        db.rollback()
        page_data = _billing_page_data(db)
        page_data["submission_key"] = submission_key or page_data["submission_key"]
        page_data["error"] = str(exc)
        page_data["server_toast"] = toast_event(str(exc), "error")
        return render(request, "new_invoice.html", db, page_data, status_code=422)

    if action == "draft":
        return RedirectResponse(toast_url(
            f"/invoices?q={invoice.invoice_number}",
            f"Invoice {invoice.invoice_number} saved as a draft.",
        ), status_code=303)
    if action == "print":
        return RedirectResponse(toast_url(
            f"/billing/invoices/{invoice.id}/receipt",
            f"Receipt {invoice.invoice_number} ready to print.",
            "success",
        ), status_code=303)
    if action == "pdf":
        return RedirectResponse(toast_url(
            f"/billing/invoices/{invoice.id}/pdf",
            f"Invoice {invoice.invoice_number} downloaded.",
            "success",
        ), status_code=303)
    return RedirectResponse(toast_url(
        f"/invoices?q={invoice.invoice_number}",
        f"Invoice {invoice.invoice_number} created for {invoice.guest_name}.",
    ), status_code=303)


@app.get("/kots", response_class=HTMLResponse)
def kots_page(
    request: Request, invoice_id: int | None = None, status: str = "all",
    db: Session = Depends(get_db),
):
    user_or_redirect(request, db)
    query = select(Kot).options(
        selectinload(Kot.guest), selectinload(Kot.issued_by), selectinload(Kot.cut_by),
    ).order_by(Kot.created_at.desc(), Kot.id.desc())
    if invoice_id is not None:
        query = query.where(Kot.invoice_id == invoice_id)
    if status == "open":
        query = query.where(Kot.status.in_(KOT_OPEN_STATUSES))
    elif status == "new":
        query = query.where(Kot.status.in_(("new", "saved", "open")))
    elif status in KOT_STATUSES:
        query = query.where(Kot.status == status)
    else:
        status = "all"
    kots = [_kot_dict(kot) for kot in db.scalars(query).all()]
    return render(request, "kots.html", db, {
        "kots": kots,
        "invoice_id": invoice_id,
        "status_filter": status,
        "status_options": [
            ("all", "All"), ("open", "Open"), ("new", "New"),
            ("preparing", "Preparing"), ("ready", "Ready"), ("served", "Served"),
        ],
        "total": round(sum(row["total"] for row in kots), 2),
        "active_page": "kots",
        "header_title": "Kitchen Order Tickets",
    })


@app.get("/kots/by-table")
def kots_by_table(
    request: Request, table: str = "", invoice_id: int | None = None,
    db: Session = Depends(get_db),
):
    user_or_redirect(request, db)
    query = select(Kot).options(selectinload(Kot.guest)).order_by(Kot.id)
    if invoice_id is not None:
        query = query.where(Kot.invoice_id == invoice_id)
    elif table.strip() and table.strip().lower() not in {"all", "walk-in"}:
        query = query.where(func.lower(Kot.table_number) == table.strip().lower())
    return JSONResponse({"kots": [_kot_dict(kot) for kot in db.scalars(query).all()]})


@app.post("/kots/api/save")
async def kots_api_save(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(422, "Invalid KOT payload.")
    check_csrf(request, str(payload.get("csrf_token", "")))
    idempotency_key = str(payload.get("idempotency_key") or "").strip()[:100]
    if idempotency_key:
        existing_kot = db.scalar(select(Kot).where(Kot.idempotency_key == idempotency_key))
        if existing_kot is not None:
            return JSONResponse({"ok": True, "kot": _kot_dict(existing_kot), "duplicate": True})
    items = _clean_kot_items(payload.get("items"))
    total = sum((Decimal(str(row["amount"])) for row in items), Decimal("0.00"))

    kot_id = str(payload.get("kot_id") or "").strip()
    kot = None
    if kot_id:
        if not kot_id.isdigit():
            raise HTTPException(422, "Invalid KOT.")
        kot = db.get(Kot, int(kot_id))
        if kot is None:
            raise HTTPException(404, "KOT not found.")
        if kot.invoice_id is not None:
            raise HTTPException(
                409,
                "This kitchen ticket is already linked to a receipt and can no longer be edited. Add a new ticket for extra items.",
            )
    invoice_id = str(payload.get("invoice_id") or "").strip()
    invoice = None
    if invoice_id:
        if not invoice_id.isdigit():
            raise HTTPException(422, "Invalid receipt for this KOT.")
        invoice = db.get(Invoice, int(invoice_id))
        if invoice is None or invoice.status == "void":
            raise HTTPException(404, "Receipt not found for this KOT.")
    guest = _kot_guest(db, payload.get("guest_id"))
    guest_name = (guest.full_name or guest.name) if guest else str(payload.get("guest_name") or "").strip()[:160]
    if kot is None:
        kot = Kot(
            idempotency_key=idempotency_key or None,
            kot_number=_next_kot_number(db),
            issued_by_name=_staff_name(user),
            created_at=local_now().astimezone(timezone.utc).replace(tzinfo=None),
            user_id=user.id,
        )
        db.add(kot)
    kot.table_number = str(payload.get("table_number") or "").strip()[:40]
    kot.guest_id = guest.id if guest else None
    kot.guest_name = guest_name
    if not kot.issued_by_name:
        kot.issued_by_name = _staff_name(user)
    kot.items = json.dumps(items)
    kot.total = total
    kot.status = "saved"
    kot.business_date = _business_date(local_now()).isoformat()
    kot.updated_at = local_now().astimezone(timezone.utc).replace(tzinfo=None)
    if invoice is not None:
        kot.invoice_id = invoice.id
    db.commit()
    return JSONResponse({
        "ok": True, "id": kot.id, "kot_number": kot.kot_number,
        "total": float(kot.total or 0), "invoice_id": kot.invoice_id,
    })


def _kot_menu_items(db: Session) -> list[CatalogItem]:
    return list(db.scalars(
        select(CatalogItem)
        .where(
            CatalogItem.active.is_(True),
            CatalogItem.category.in_(("restaurant", "food", "beverage")),
        )
        .order_by(CatalogItem.sort_order, CatalogItem.name)
    ).all())


def _kot_menu_dict(item: CatalogItem) -> dict:
    return {
        "id": item.id,
        "name": item.name,
        "rate": float(item.rate or 0),
        "category": item.category or "food",
        "group": item.menu_group or "Menu",
        "unit": item.unit or "pcs",
        "taxable": bool(item.taxable),
        "note": MENU_NOTES.get((item.menu_group or "", item.name), ""),
    }


def _occupied_rooms(db: Session) -> list[dict]:
    """Rooms with a checked-in guest — the room picker for both KOT screens."""
    stays = db.scalars(
        select(Stay)
        .options(selectinload(Stay.guest), selectinload(Stay.room))
        .where(Stay.status == "checked_in")
        .order_by(Stay.room_number, Stay.id)
    ).all()
    rooms = []
    for stay in stays:
        room = stay.room or db.get(Room, stay.room_id)
        if room is None or not room.active:
            continue
        guest = stay.guest or (db.get(Guest, stay.guest_id) if stay.guest_id else None)
        rooms.append({
            "id": room.id,
            "number": room.number,
            "type": room.type,
            "stay_id": stay.id,
            "guest_id": stay.guest_id,
            "guest_name": stay.guest_name or (guest.full_name or guest.name if guest else "") or "Guest",
            "check_in": local_datetime(stay.check_in, "%d %b · %H:%M") if stay.check_in else "",
        })
    return rooms


def _api_user(request: Request, db: Session) -> User:
    """Resolve the signed-in user for a JSON client.

    The page routes answer anonymous callers with a 303 to ``/login``, which a
    phone app cannot act on, so these report 401 instead. ``/api`` is not in
    ``STAFF_ALLOWED_SECTIONS`` (that list is written for page paths) and kitchen
    tickets are front-desk work, so both roles are allowed here.
    """
    try:
        user = auth.current_user(request, db)
    except HTTPException as exc:
        if exc.status_code in (301, 302, 303, 307, 308):
            raise HTTPException(401, "Sign in to continue.") from exc
        raise
    if user.must_change_password:
        raise HTTPException(403, "Set a new password in the web app before using the mobile app.")
    return user


def _api_room_board(db: Session) -> dict:
    """The web room board, serialised for the mobile app.

    Uses the same ``_room_board_data`` source as ``/rooms`` so the phone and the
    front desk see identical statuses, guests and balances. Only active rooms
    (and no automated-test rooms) are included.
    """
    data = _room_board_data(db)
    board = []
    for row in _filter_room_rows(data["room_rows"], "all"):
        room: Room = row["room"]
        stay: Stay | None = row["stay"]
        guest: Guest | None = row["guest"]
        photo = row.get("photo") or {}
        board.append({
            "id": room.id,
            "number": room.number,
            "type": room.type,
            "floor": room.floor,
            "status": row["status"],
            "housekeeping_status": room.housekeeping_status,
            "guest_name": (
                (stay.guest_name if stay else "") or (guest.name if guest else "")
            ),
            "guest_phone": (stay.guest_phone if stay else "") or "",
            "stay_id": stay.id if stay else None,
            "check_in": local_datetime(stay.check_in) if stay and stay.check_in else "",
            "check_out": (
                local_datetime(stay.expected_checkout)
                if stay and stay.expected_checkout else ""
            ),
            "nights": stay.nights if stay else 0,
            "nightly_rate": float(room.nightly_rate or 0),
            "balance": row["balance"],
            "stay_duration": row["stay_duration"] or "",
            "photo": photo.get("path", ""),
        })
    return {
        "board": board,
        "counts": data["room_counts"],
        "percentages": data["room_percentages"],
        "total": data["room_total"],
        "business_date": data["business_date"],
    }


@app.get("/api/rooms")
def api_rooms(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    """Rooms for the mobile app.

    ``rooms`` keeps its original meaning — rooms with a checked-in guest, used
    by the KOT composer. ``room_board`` mirrors the web Room Board so the phone
    can show every room and its live status. ``csrf`` rides along because the
    client must post it back on ``/mobile/kot/save``, and signing in rotates
    the token.
    """
    _api_user(request, db)
    board = _api_room_board(db)
    return JSONResponse({
        "rooms": _occupied_rooms(db),
        "room_board": board["board"],
        "room_counts": board["counts"],
        "room_total": board["total"],
        "business_date": board["business_date"],
        "csrf": csrf(request),
    })


@app.get("/api/menu")
def api_menu(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    """Active restaurant menu items for the mobile KOT app."""
    _api_user(request, db)
    return JSONResponse({
        "menu": [_kot_menu_dict(item) for item in _kot_menu_items(db)],
        "csrf": csrf(request),
    })


def _open_kots(db: Session) -> list[dict]:
    return [
        _kot_dict(kot) for kot in db.scalars(
            select(Kot).options(
                selectinload(Kot.guest), selectinload(Kot.issued_by),
                selectinload(Kot.cut_by),
            )
            .where(Kot.status.in_(KOT_OPEN_STATUSES))
            .order_by(Kot.created_at.asc(), Kot.id.asc())
        ).all()
    ]


def _kot_delete_blocker(db: Session, kot: Kot) -> str | None:
    """Explain why a ticket cannot be deleted, or return None when it is safe.

    Deleting reverses the room-folio charges the KOT posted, so it is refused
    once any of those charges (or the ticket itself) has reached an invoice.
    """
    if kot.invoice_id is not None:
        return "This KOT is already on a receipt."
    charge_on_invoice = db.scalar(
        select(func.count(RoomCharge.id)).where(
            RoomCharge.kot_id == kot.id, RoomCharge.invoice_number != "",
        )
    )
    if charge_on_invoice:
        return "This KOT is already on a receipt."
    billed_items = db.scalar(
        select(func.count(InvoiceItem.id)).join(
            Invoice, InvoiceItem.invoice_id == Invoice.id,
        ).where(
            InvoiceItem.kot_id == kot.id, Invoice.status != "void",
        )
    )
    linked_charge_items = db.scalar(
        select(func.count(InvoiceItem.id)).join(
            Invoice, InvoiceItem.invoice_id == Invoice.id,
        ).join(
            RoomCharge, InvoiceItem.room_charge_id == RoomCharge.id,
        ).where(
            RoomCharge.kot_id == kot.id, Invoice.status != "void",
        )
    )
    if billed_items or linked_charge_items:
        return "This KOT is already on a receipt."
    return None


def _delete_kot(db: Session, kot: Kot) -> int:
    """Delete the ticket and the room charges it created; return charge count."""
    charges = db.scalars(select(RoomCharge).where(RoomCharge.kot_id == kot.id)).all()
    for charge in charges:
        db.delete(charge)
    db.delete(kot)
    db.flush()
    return len(charges)


@app.get("/api/kots")
def api_kots(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    """Open kitchen tickets for the mobile app, newest last.

    Any signed-in device can see and cut them; the ticket lives on the server,
    so it does not matter which phone created it.
    """
    _api_user(request, db)
    return JSONResponse({"kots": _open_kots(db), "csrf": csrf(request)})


@app.post("/api/kots/{kot_id}/cut")
async def api_kot_cut(
    request: Request, kot_id: int, db: Session = Depends(get_db),
) -> JSONResponse:
    """Cut a KOT from the mobile app and record the signed-in user as the cook.

    When ``kot_double_confirm`` is on, the first call answers ``428`` so the
    client can ask again; the second call must send ``confirm: true``.
    """
    user = _api_user(request, db)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(422, "Invalid KOT payload.")
    check_csrf(request, str(payload.get("csrf_token", "")))

    kot = db.get(Kot, kot_id)
    if kot is None:
        raise HTTPException(404, "KOT not found.")

    settings = _billing_settings(db)
    double_confirm = settings.get("kot_double_confirm", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }
    confirmed = payload.get("confirm") in {True, 1, "1", "true", "yes", "on"}
    if double_confirm and not confirmed:
        raise HTTPException(428, "Confirm the KOT again before cutting it.")

    current = _kot_status(kot.status)
    if current not in {"new", "preparing"}:
        raise HTTPException(
            409, f"KOT {kot.kot_number} is already {_kot_status_label(current).lower()}.",
        )

    now_utc = local_now().astimezone(timezone.utc).replace(tzinfo=None)
    result = db.execute(
        update(Kot)
        .where(Kot.id == kot.id, Kot.status.in_(("new", "preparing", "saved", "open")))
        .values(status="ready", cut_at=now_utc, cut_by_id=user.id, updated_at=now_utc)
    )
    if result.rowcount == 0:
        db.rollback()
        raise HTTPException(
            409, f"KOT {kot.kot_number} was already cut on another device.",
        )
    _audit(
        db, user, "kot.cut", "kot", kot.kot_number,
        f"Ready by {_staff_name(user)} · room {kot.room_number or kot.table_number or 'walk-in'}",
    )
    db.commit()
    saved_kot = db.get(Kot, kot.id)
    if saved_kot is None:
        raise HTTPException(409, "This KOT was removed by another device.")
    return JSONResponse({"ok": True, "kot": _kot_dict(saved_kot)})


@app.post("/api/kots/{kot_id}/status")
async def api_kot_status(
    request: Request, kot_id: int, db: Session = Depends(get_db),
) -> JSONResponse:
    """Move a KOT to preparing/ready/served from the mobile app.

    Mirrors the web forms: forward-only transitions, and ``ready`` records the
    cook and may need the same double confirmation as ``/api/kots/{id}/cut``.
    """
    user = _api_user(request, db)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(422, "Invalid KOT payload.")
    check_csrf(request, str(payload.get("csrf_token", "")))

    kot = db.get(Kot, kot_id)
    if kot is None:
        raise HTTPException(404, "KOT not found.")

    target = str(payload.get("status") or "").strip()
    current = _kot_status(kot.status)
    if not _kot_can_transition(current, target):
        raise HTTPException(409, "That kitchen status change is not allowed.")

    if target == "ready":
        settings = _billing_settings(db)
        double_confirm = settings.get("kot_double_confirm", "1").strip().lower() not in {
            "0", "false", "no", "off",
        }
        confirmed = payload.get("confirm") in {True, 1, "1", "true", "yes", "on"}
        if double_confirm and not confirmed:
            raise HTTPException(428, "Confirm the KOT again before cutting it.")

    now_utc = local_now().astimezone(timezone.utc).replace(tzinfo=None)
    values = {"status": target, "updated_at": now_utc}
    if target == "ready" and kot.cut_at is None:
        values["cut_at"] = now_utc
        values["cut_by_id"] = user.id
    result = db.execute(
        update(Kot)
        .where(Kot.id == kot.id, Kot.status == kot.status)
        .values(**values)
    )
    if result.rowcount == 0:
        db.rollback()
        raise HTTPException(409, "This KOT changed on another device. Refresh and retry.")
    _audit(db, user, "kot.status", "kot", kot.kot_number, f"{current} → {target}")
    db.commit()
    saved_kot = db.get(Kot, kot.id)
    if saved_kot is None:
        raise HTTPException(409, "This KOT was removed by another device.")
    return JSONResponse({"ok": True, "kot": _kot_dict(saved_kot)})


@app.post("/api/kots/{kot_id}/delete")
async def api_kot_delete(
    request: Request, kot_id: int, db: Session = Depends(get_db),
) -> JSONResponse:
    """Delete a ticket from the kitchen board and reverse its room charges.

    The client must send ``confirm: true`` so an accidental tap cannot wipe a
    ticket. Tickets already billed to an invoice are refused.
    """
    user = _api_user(request, db)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(422, "Invalid KOT payload.")
    check_csrf(request, str(payload.get("csrf_token", "")))

    kot = db.get(Kot, kot_id)
    if kot is None:
        raise HTTPException(404, "KOT not found.")
    confirmed = payload.get("confirm") in {True, 1, "1", "true", "yes", "on"}
    if not confirmed:
        raise HTTPException(428, "Confirm deleting the KOT.")

    blocker = _kot_delete_blocker(db, kot)
    if blocker:
        raise HTTPException(409, blocker)

    kot_number = kot.kot_number
    charges = _delete_kot(db, kot)
    _audit(
        db, user, "kot.delete", "kot", kot_number,
        f"Deleted · {charges} room charge(s) reversed",
    )
    db.commit()
    return JSONResponse({
        "ok": True,
        "kot_number": kot_number,
        "reversed_charges": charges,
    })


@app.get("/api/kots/stream")
async def api_kots_stream(request: Request):
    """Server-sent events so the kitchen display updates without a refresh.

    The server polls its own table every couple of seconds and only pushes when
    the open-ticket set (count or newest update) changes.
    """
    session = SessionLocal()
    try:
        _api_user(request, session)
    finally:
        session.close()

    async def events():
        last = None
        yield "retry: 3000\n\n"
        while not await request.is_disconnected():
            session = SessionLocal()
            try:
                count, newest = session.execute(
                    select(func.count(Kot.id), func.max(Kot.updated_at))
                    .where(Kot.status.in_(KOT_OPEN_STATUSES))
                ).one()
            finally:
                session.close()
            version = f"{count}:{newest.isoformat() if newest else ''}"
            if version != last:
                last = version
                yield f"data: {json.dumps({'version': version})}\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/mobile/kot", response_class=HTMLResponse)
def mobile_kot_page(
    request: Request, room_id: int | None = None, mode: str = "",
    db: Session = Depends(get_db),
):
    """Phone-first KOT entry for waiters: room or individual guest.

    Room KOTs post their items to the occupied room's folio so checkout
    already has the food charges. Individual / walk-in KOTs go to the kitchen
    without a room bill and are paid at the counter.
    """
    user_or_redirect(request, db)
    rooms = _occupied_rooms(db)
    requested_mode = mode.strip().lower()
    initial_mode = (
        "walkin"
        if requested_mode in {"walkin", "walk-in", "individual"}
        else "room"
    )
    if room_id is not None:
        initial_mode = "room"
    elif initial_mode == "room" and not rooms:
        initial_mode = "walkin"
    menu = [_kot_menu_dict(item) for item in _kot_menu_items(db)]
    open_kots = [
        _kot_dict(kot) for kot in db.scalars(
            select(Kot).options(
                selectinload(Kot.guest), selectinload(Kot.issued_by),
                selectinload(Kot.cut_by),
            )
            .where(Kot.status.in_(KOT_OPEN_STATUSES))
            .order_by(Kot.created_at.asc(), Kot.id.asc())
        ).all()
    ]
    today = _business_date(local_now()).isoformat()
    served_kots = [
        _kot_dict(kot) for kot in db.scalars(
            select(Kot).options(
                selectinload(Kot.guest), selectinload(Kot.issued_by),
                selectinload(Kot.cut_by),
            )
            .where(Kot.status == "served", Kot.business_date == today)
            .order_by(Kot.updated_at.desc(), Kot.id.desc())
            .limit(20)
        ).all()
    ]
    return render(request, "mobile_kot.html", db, {
        "rooms_data": rooms,
        "menu_items": menu,
        "open_kots": open_kots,
        "served_kots": served_kots,
        "selected_room_id": room_id,
        "initial_mode": initial_mode,
        "active_page": "kots",
        "header_title": "Mobile KOT",
    })


def _kot_room_charge_category(item: dict) -> str:
    category = str(item.get("category") or "").lower()
    group = str(item.get("menu_group") or "").lower()
    if category in {"beverage", "beverages", "drink", "drinks", "bar"}:
        return "beverage"
    if any(word in group for word in ("beverage", "drink", "tea", "coffee", "bar", "juice")):
        return "beverage"
    return "food"


@app.post("/mobile/kot/save")
async def mobile_kot_save(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(422, "Invalid KOT payload.")
    check_csrf(request, str(payload.get("csrf_token", "")))
    try:
        items = _clean_kot_items(payload.get("items"))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    raw_room_id = str(payload.get("room_id") or "").strip()
    idempotency_key = str(payload.get("idempotency_key") or "").strip()[:100]
    if idempotency_key:
        existing_kot = db.scalar(select(Kot).where(Kot.idempotency_key == idempotency_key))
        if existing_kot is not None:
            return JSONResponse({"ok": True, "kot": _kot_dict(existing_kot), "duplicate": True})
    mode = str(payload.get("mode") or "").strip().lower()
    walk_in = mode == "walkin" or (
        not mode and not raw_room_id.isdigit() and bool(
            str(payload.get("guest_name") or payload.get("table_number") or "").strip()
        )
    )
    room = None
    stay = None
    if walk_in:
        guest_name = str(payload.get("guest_name") or "").strip()[:160] or "Walk-in guest"
        table_number = str(payload.get("table_number") or "").strip()[:40] or "Walk-in"
    else:
        if not raw_room_id.isdigit():
            raise HTTPException(422, "Choose the room for this KOT, or switch to Walk-in.")
        room = db.get(Room, int(raw_room_id))
        if room is None or not room.active:
            raise HTTPException(404, "Room not found.")
        stay = db.scalar(
            select(Stay).where(Stay.room_id == room.id, Stay.status == "checked_in")
        )
        if stay is None:
            raise HTTPException(422, f"Room {room.number} has no checked-in guest.")

    for item in items:
        # Menu items are re-priced from the catalog so a phone cannot change
        # the rate. Items without a catalog id are manual entries typed on the
        # device; they keep the validated name, rate and quantity above.
        if item.get("catalog_id"):
            catalog_item = db.get(CatalogItem, int(item["catalog_id"]))
            if catalog_item is None or not catalog_item.active:
                raise HTTPException(422, "One of the selected menu items is no longer available.")
            item.update({
                "particular": catalog_item.name,
                "rate": float(catalog_item.rate or 0),
                "category": catalog_item.category or "food",
                "menu_group": catalog_item.menu_group or "",
                "unit": catalog_item.unit or "pcs",
                "taxable": bool(catalog_item.taxable),
            })
            item["amount"] = float((
                Decimal(str(item["qty"])) * Decimal(str(item["rate"]))
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        else:
            category = str(item.get("category") or "food").strip().lower() or "food"
            if category not in {"food", "beverage", "service", "manual"}:
                category = "food"
            item["category"] = category
            item["menu_group"] = str(item.get("menu_group") or "Manual").strip()[:80] or "Manual"
            item["unit"] = str(item.get("unit") or "pcs").strip()[:30] or "pcs"
            item["taxable"] = bool(item.get("taxable", True))
            item["catalog_id"] = None
    total = sum((Decimal(str(row["amount"])) for row in items), Decimal("0.00"))

    guest = db.get(Guest, stay.guest_id) if stay and stay.guest_id else None
    if not walk_in:
        guest_name = stay.guest_name or (guest.full_name or guest.name if guest else "") or "Guest"
    now_utc = local_now().astimezone(timezone.utc).replace(tzinfo=None)
    kot = Kot(
        idempotency_key=idempotency_key or None,
        kot_number=_next_kot_number(db),
        room_id=room.id if room else None,
        room_number=room.number if room else "",
        table_number=table_number if walk_in else room.number,
        guest_id=(stay.guest_id or None) if stay else None,
        guest_name=guest_name,
        issued_by_name=(
            str(payload.get("issued_by_name") or "").strip()[:160] or _staff_name(user)
        ),
        items=json.dumps(items),
        total=total,
        status="new",
        notes=str(payload.get("notes") or "").strip()[:500],
        business_date=_business_date(local_now()).isoformat(),
        created_at=now_utc,
        updated_at=now_utc,
        user_id=user.id,
    )
    db.add(kot)
    db.flush()

    if not walk_in:
        charge_date = _business_date(local_now()).isoformat()
        for item in items:
            amount = Decimal(str(item["amount"]))
            if amount <= 0:
                continue
            db.add(RoomCharge(
                stay_id=stay.id,
                room_number=room.number,
                description=str(item["particular"])[:240],
                category=_kot_room_charge_category(item),
                quantity=Decimal(str(item["qty"])),
                unit_price=Decimal(str(item["rate"])),
                amount=amount,
                charge_date=charge_date,
                created_at=now_utc,
                user_id=user.id,
                kot_id=kot.id,
            ))
        db.flush()
        linked_invoice = _invoice_linked_to_stay(db, stay)
        if linked_invoice is not None:
            _sync_stay_charges_to_invoice(db, stay, linked_invoice)
        _audit(
            db, user, "kot.create_room", "kot", kot.kot_number,
            f"Room {room.number} · {len(items)} items · {total:.2f} posted to folio",
        )
    else:
        _audit(
            db, user, "kot.create_walkin", "kot", kot.kot_number,
            f"{table_number} · {guest_name} · {len(items)} items · {total:.2f} (pay at counter)",
        )
    db.commit()
    return JSONResponse({
        "ok": True,
        "id": kot.id,
        "kot_number": kot.kot_number,
        "mode": "walkin" if walk_in else "room",
        "room_number": room.number if room else "",
        "table_number": kot.table_number,
        "guest_name": kot.guest_name,
        "total": float(kot.total or 0),
    })


@app.get("/kitchen", response_class=HTMLResponse)
def kitchen_page(request: Request, db: Session = Depends(get_db)):
    """Kitchen display: pending room KOTs, cut confirmation, and price setup."""
    user = user_or_redirect(request, db)
    settings = _billing_settings(db)
    double_confirm = settings.get("kot_double_confirm", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }
    open_kots = [
        _kot_dict(kot) for kot in db.scalars(
            select(Kot).options(
                selectinload(Kot.guest), selectinload(Kot.issued_by),
                selectinload(Kot.cut_by),
            )
            .where(Kot.status.in_(KOT_OPEN_STATUSES))
            .order_by(Kot.created_at.asc(), Kot.id.asc())
        ).all()
    ]
    groups = {"new": [], "preparing": [], "ready": []}
    for kot in open_kots:
        groups.setdefault(kot["status"], []).append(kot)
    menu_items = [_kot_menu_dict(item) for item in _kot_menu_items(db)] if user.role == "admin" else []
    return render(request, "kitchen.html", db, {
        "new_kots": groups.get("new", []),
        "preparing_kots": groups.get("preparing", []),
        "ready_kots": groups.get("ready", []),
        "menu_items": menu_items,
        "kot_double_confirm": double_confirm,
        "active_page": "kitchen",
        "header_title": "Kitchen Display",
    })


@app.post("/kots/{kot_id}/cut")
async def kot_cut(request: Request, kot_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    kot = db.get(Kot, kot_id)
    if kot is None:
        raise HTTPException(404, "KOT not found.")
    next_url = str(form.get("next") or "").strip()
    if not (next_url.startswith("/kitchen") or next_url.startswith("/kots")
            or next_url.startswith("/mobile/kot")):
        next_url = "/kitchen"
    settings = _billing_settings(db)
    double_confirm = settings.get("kot_double_confirm", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }
    confirmed = str(form.get("cut_confirmed", "")).strip().lower() in {"1", "true", "yes", "on"}
    if double_confirm and not confirmed:
        return RedirectResponse(
            toast_url(next_url, "Confirm the KOT again before cutting it.", "warning"),
            status_code=303,
        )
    current = _kot_status(kot.status)
    if current not in {"new", "preparing"}:
        return RedirectResponse(
            toast_url(next_url, f"KOT {kot.kot_number} is already {_kot_status_label(current).lower()}.",
                       "warning"),
            status_code=303,
        )
    now_utc = local_now().astimezone(timezone.utc).replace(tzinfo=None)
    changed = db.execute(
        update(Kot)
        .where(Kot.id == kot.id, Kot.status == kot.status)
        .values(status="ready", cut_at=now_utc, cut_by_id=user.id, updated_at=now_utc)
    )
    if changed.rowcount != 1:
        db.rollback()
        return RedirectResponse(
            toast_url(next_url, "This KOT changed on another device. Refresh before cutting it.", "warning"),
            status_code=303,
        )
    _audit(
        db, user, "kot.cut", "kot", kot.kot_number,
        f"Ready by {_staff_name(user)} · room {kot.room_number or kot.table_number or 'walk-in'}",
    )
    db.commit()
    return RedirectResponse(
        toast_url(next_url, f"KOT {kot.kot_number} cut and marked ready.", "success"),
        status_code=303,
    )


@app.post("/kots/{kot_id}/delete")
async def kot_delete(request: Request, kot_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    kot = db.get(Kot, kot_id)
    if kot is None:
        raise HTTPException(404, "KOT not found.")
    next_url = str(form.get("next") or "").strip()
    if not (next_url.startswith("/kitchen") or next_url.startswith("/kots")
            or next_url.startswith("/mobile/kot")):
        next_url = "/kitchen"
    blocker = _kot_delete_blocker(db, kot)
    if blocker:
        return RedirectResponse(
            toast_url(next_url, blocker, "warning"),
            status_code=303,
        )
    kot_number = kot.kot_number
    charges = _delete_kot(db, kot)
    _audit(
        db, user, "kot.delete", "kot", kot_number,
        f"Deleted · {charges} room charge(s) reversed",
    )
    db.commit()
    return RedirectResponse(
        toast_url(
            next_url,
            f"KOT {kot_number} deleted; {charges} room charge(s) reversed.",
            "success",
        ),
        status_code=303,
    )


@app.post("/kitchen/settings")
async def kitchen_settings_save(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can change kitchen settings.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    enabled = str(form.get("kot_double_confirm", "")).strip().lower() in {"1", "on", "true", "yes"}
    db.merge(HotelSetting(
        key="kot_double_confirm",
        value="1" if enabled else "0",
    ))
    _audit(
        db, user, "settings.kot_double_confirm", "setting", "kot_double_confirm",
        "enabled" if enabled else "disabled",
    )
    db.commit()
    return RedirectResponse(
        toast_url("/kitchen", "Double confirmation enabled." if enabled else "Double confirmation disabled.",
                  "success" if enabled else "warning"),
        status_code=303,
    )


@app.post("/kitchen/items/{item_id}/price")
async def kitchen_item_price(
    request: Request, item_id: int, db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can change menu prices.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    item = db.get(CatalogItem, item_id)
    if item is None or item.category not in {"restaurant", "food", "beverage"}:
        raise HTTPException(404, "Menu item not found.")
    try:
        price = _bounded_money(Decimal(str(form.get("price", "")).strip()), "Price")
    except (InvalidOperation, ValueError):
        return RedirectResponse(
            toast_url("/kitchen", "Enter a valid menu price between 0 and 10 crore.", "error"),
            status_code=303,
        )
    old_price = item.rate or Decimal("0")
    item.rate = price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    _audit(
        db, user, "catalog.price", "catalog_item", str(item.id),
        f"{item.name}: {old_price:.2f} → {item.rate:.2f}",
    )
    db.commit()
    return RedirectResponse(
        toast_url("/kitchen", f"{item.name} price updated to {item.rate:.2f}.", "success"),
        status_code=303,
    )


@app.post("/kots/{kot_id}/status")
async def kot_set_status(request: Request, kot_id: int, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    kot = db.get(Kot, kot_id)
    if kot is None:
        raise HTTPException(404, "KOT not found.")
    target = str(form.get("status", "")).strip()
    current = _kot_status(kot.status)
    next_url = str(form.get("next") or "").strip()
    if not (next_url.startswith("/kitchen") or next_url.startswith("/kots")
            or next_url.startswith("/mobile/kot")):
        next_url = "/kots"
    if not _kot_can_transition(current, target):
        return RedirectResponse(
            toast_url(next_url, "That kitchen status change is not allowed.", "warning"),
            status_code=303,
        )
    now_utc = local_now().astimezone(timezone.utc).replace(tzinfo=None)
    values = {"status": target, "updated_at": now_utc}
    if target == "ready" and kot.cut_at is None:
        values["cut_at"] = now_utc
        values["cut_by_id"] = user.id
    changed = db.execute(
        update(Kot).where(Kot.id == kot.id, Kot.status == kot.status).values(**values)
    )
    if changed.rowcount == 0:
        db.rollback()
        raise HTTPException(409, "This KOT changed on another device. Refresh and retry.")
    _audit(db, user, "kot.status", "kot", kot.kot_number, f"{current} → {target}")
    db.commit()
    return RedirectResponse(
        toast_url(next_url, f"KOT {kot.kot_number} marked {_kot_status_label(target).lower()}.", "success"),
        status_code=303,
    )


@app.get("/kots/{kot_id}/view", response_class=HTMLResponse)
def kot_view(request: Request, kot_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    kot = db.get(Kot, kot_id)
    if kot is None:
        raise HTTPException(404, "KOT not found.")
    items = _kot_items(kot)
    return render(request, "kot_view.html", db, {
        "kot": kot, "items": items, "total": float(kot.total or 0),
        "status_label": _kot_status_label(kot.status),
        "next_status": _kot_next_status(kot.status),
        "next_status_label": _kot_status_label(_kot_next_status(kot.status))
        if _kot_next_status(kot.status) else "",
        "active_page": "kots", "header_title": f"KOT {kot.kot_number}",
    })


@app.get("/kots/{kot_id}/print", response_class=HTMLResponse)
def kot_print(request: Request, kot_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    kot = db.get(Kot, kot_id)
    if kot is None:
        raise HTTPException(404, "KOT not found.")
    settings = _billing_settings(db)
    return render(request, "print_kot.html", db, {
        "kot": kot,
        "items": _kot_items(kot),
        "total": float(kot.total or 0),
        "kot_guest_name": kot.guest_name or (kot.guest.full_name or kot.guest.name if kot.guest else ""),
        "hotel_settings": settings,
        "today": local_now().strftime("%Y-%m-%d %H:%M"),
    })


def _invoice_has_active_stays(db: Session, invoice: Invoice) -> bool:
    """Keep an active room stay attached to a usable draft/issued folio."""
    active_by_stay = db.scalar(select(Stay.id).where(
        Stay.status == "checked_in", Stay.id == invoice.stay_id,
    ).limit(1)) if invoice.stay_id is not None else None
    if active_by_stay is not None:
        return True
    return db.scalar(select(Stay.id).where(
        Stay.status == "checked_in",
        Stay.invoice_number == invoice.invoice_number,
    ).limit(1)) is not None


@app.post("/billing/invoices/{invoice_id}/delete-draft")
async def delete_invoice_draft(
    request: Request, invoice_id: int, csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can delete draft receipts.")
    check_csrf(request, csrf_token)
    invoice = db.get(Invoice, invoice_id)
    if invoice is None or invoice.status != "draft":
        raise HTTPException(404, "Draft receipt not found.")
    _draft_access(invoice, user, db=db)
    if _invoice_has_active_stays(db, invoice):
        raise HTTPException(
            409,
            "This draft is linked to an active checked-in stay. Complete checkout or move the stay to another folio before deleting it.",
        )
    number = invoice.invoice_number
    db.delete(invoice)
    _audit(db, user, "invoice.delete_draft", "invoice", number, "Draft discarded.")
    db.commit()
    return RedirectResponse(toast_url("/invoices?status=draft", "Draft receipt deleted.", "warning"), status_code=303)


@app.post("/billing/invoices/{invoice_id}/void")
async def void_invoice(
    request: Request, invoice_id: int, csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can void receipts.")
    check_csrf(request, csrf_token)
    invoice = db.get(Invoice, invoice_id)
    if invoice is None or invoice.status in {"draft", "void"}:
        raise HTTPException(404, "Issued receipt not found.")
    if _invoice_has_active_stays(db, invoice):
        raise HTTPException(
            409,
            "This receipt is linked to an active checked-in stay. Complete checkout before voiding the receipt.",
        )
    expected_status = invoice.status
    has_payment = select(Payment.id).where(or_(
        Payment.invoice_id == invoice.id,
        (Payment.invoice_id.is_(None)) & (Payment.invoice_number == invoice.invoice_number),
    )).exists()
    changed = db.execute(
        update(Invoice)
        .where(
            Invoice.id == invoice.id,
            Invoice.status == expected_status,
            Invoice.status.notin_(("draft", "void")),
            ~has_payment,
        )
        .values(status="void")
        .execution_options(synchronize_session=False)
    )
    if changed.rowcount != 1:
        db.rollback()
        raise HTTPException(
            409,
            "This receipt changed or has recorded payments. Refresh it; refund recorded payments instead of voiding the receipt.",
        )
    invoice.status = "void"
    _audit(db, user, "invoice.void", "invoice", invoice.invoice_number,
           f"Voided {invoice.total} {invoice.invoice_type}")
    db.commit()
    return RedirectResponse(toast_url("/invoices?status=void", f"Invoice {invoice.invoice_number} voided.", "warning"), status_code=303)


def _load_invoice_for_print(db: Session, invoice_id: int) -> Invoice:
    invoice = db.scalar(select(Invoice).options(
        selectinload(Invoice.guest), selectinload(Invoice.room),
        selectinload(Invoice.items),
    ).where(Invoice.id == invoice_id))
    if not invoice:
        raise HTTPException(404, "Receipt not found.")
    return invoice


def _receipt_context(
    invoice: Invoice, settings: dict[str, str], *,
    paper: str | None = None, auto_print: bool | None = None,
) -> dict[str, object]:
    """What the thermal receipt prints.

    Every value is read from the stored invoice, never recomputed from the
    catalogue, so a receipt reprinted after the bill was paid, voided or
    corrected still shows exactly what was issued.
    """
    config = _receipt_printer_config(settings)
    if paper in {"58", "80"}:
        config["paper"] = paper

    date_format = settings.get("date_format", "DD/MM/YYYY")
    date_pattern = "%Y-%m-%d" if date_format == "YYYY-MM-DD" else "%d/%m/%Y"
    bill_type = (invoice.bill_type or "tax").strip().lower()
    total = float(invoice.total or 0)
    paid = float(invoice.paid_amount or 0)
    return {
        "invoice": invoice,
        "hotel_settings": settings,
        "printer_config": config,
        "printer_logo_src": _printer_logo_source(settings),
        "receipt_title": BILL_TYPE_LABELS.get(bill_type, "Tax Invoice").upper(),
        "copy_label": invoice.copy_label or settings.get("invoice_copy") or "Customer Copy",
        "receipt_date": local_datetime(invoice.issue_date, date_pattern),
        "receipt_time": local_datetime(invoice.issue_date, "%H:%M"),
        "status_text": payment_status(total, paid),
        "amount_words": amount_in_words(total),
        "auto_print": (config["workflow"] == "direct") if auto_print is None else auto_print,
    }


@app.get("/billing/invoices/{invoice_id}/print", response_class=HTMLResponse)
def print_invoice_page(
    request: Request, invoice_id: int, preview: bool = False,
    receipt: bool = False, db: Session = Depends(get_db),
):
    user_or_redirect(request, db)
    invoice = _load_invoice_for_print(db, invoice_id)
    settings = _billing_settings(db)
    return render(request, "receipt.html", db, _receipt_context(
        invoice, settings, auto_print=False if preview else None,
    ))


@app.get("/billing/invoices/{invoice_id}/pdf")
def invoice_pdf(request: Request, invoice_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    invoice = db.scalar(select(Invoice).options(selectinload(Invoice.guest), selectinload(Invoice.room), selectinload(Invoice.items)).where(Invoice.id == invoice_id))
    if not invoice:
        raise HTTPException(404, "Receipt not found.")
    settings = _billing_settings(db)
    try:
        from weasyprint import HTML
        html = templates.get_template("print_invoice.html").render(
            request=request, invoice=invoice, auto_print=False,
            is_preview=False,
            hotel_settings=settings,
            printer_config=_printer_config(settings),
            printer_logo_src=_printer_logo_source(settings, for_pdf=True),
        )
        pdf = HTML(string=html, base_url=str(ROOT)).write_pdf()
    except Exception:
        # Browser-print fallback keeps the invoice layout available when PDF
        # generation fails, without changing the receipt-only /print page.
        return RedirectResponse(
            f"/billing/invoices/{invoice_id}/invoice?fallback=1", status_code=303,
        )
    _save_pdf_copy(pdf, "invoices", f"{invoice.invoice_number}.pdf")
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{invoice.invoice_number}.pdf"',
    })


@app.get("/billing/invoices/{invoice_id}/receipt", response_class=HTMLResponse)
def invoice_receipt(
    request: Request, invoice_id: int, paper: str | None = None,
    preview: bool = False, db: Session = Depends(get_db),
):
    """The thermal receipt — printable for every status, including paid and void."""
    user_or_redirect(request, db)
    invoice = _load_invoice_for_print(db, invoice_id)
    settings = _billing_settings(db)
    return render(request, "receipt.html", db, _receipt_context(
        invoice, settings, paper=paper, auto_print=False if preview else None,
    ))


@app.get("/billing/invoices/{invoice_id}/invoice", response_class=HTMLResponse)
def invoice_page(
    request: Request, invoice_id: int, db: Session = Depends(get_db),
):
    """The full invoice layout, opened from the receipt's View Invoice action."""
    user_or_redirect(request, db)
    invoice = _load_invoice_for_print(db, invoice_id)
    settings = _billing_settings(db)
    return render(request, "print_invoice.html", db, {
        "invoice": invoice,
        "auto_print": False,
        "is_preview": False,
        "receipt_mode": False,
        "hotel_settings": settings,
        "printer_config": _printer_config(settings),
        "printer_logo_src": _printer_logo_source(settings),
    })


@app.get("/billing/invoices/{invoice_id}/receipt.pdf")
def invoice_receipt_pdf(
    request: Request, invoice_id: int, paper: str | None = None,
    db: Session = Depends(get_db),
):
    user_or_redirect(request, db)
    invoice = _load_invoice_for_print(db, invoice_id)
    settings = _billing_settings(db)
    context = _receipt_context(invoice, settings, paper=paper, auto_print=False)
    try:
        from weasyprint import HTML

        context["printer_logo_src"] = _printer_logo_source(settings, for_pdf=True)
        html = templates.get_template("receipt.html").render(request=request, **context)
        pdf = HTML(string=html, base_url=str(ROOT)).write_pdf()
    except Exception:
        suffix = f"?paper={paper}" if paper in {"58", "80"} else ""
        return RedirectResponse(
            f"/billing/invoices/{invoice_id}/receipt{suffix}", status_code=303,
        )
    _save_pdf_copy(pdf, "receipts", f"{invoice.invoice_number}-receipt.pdf")
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{invoice.invoice_number}-receipt.pdf"',
    })


@app.get("/invoices/{invoice_id}/collect", response_class=HTMLResponse)
def collect_modal(request: Request, invoice_id: int, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    invoice = db.scalar(select(Invoice).options(selectinload(Invoice.guest), selectinload(Invoice.room)).where(Invoice.id == invoice_id))
    if not invoice or invoice.status not in {"issued", "partial", "paid"} or invoice.balance <= 0:
        return HTMLResponse('<div class="fixed inset-0 z-50 grid place-items-center" style="background:rgba(27,58,42,.45);padding:1rem"><div class="rounded-2xl p-6 max-w-sm w-full text-center" style="background:var(--color-surface,#fff);box-shadow:0 24px 60px rgba(27,58,42,.25)"><p class="font-bold mb-2" style="color:var(--color-primary,#2E7D3E)">Receipt Settled</p><p class="text-sm mb-4" style="color:#6B6B60">This receipt has no outstanding balance.</p><button onclick="this.closest(\'.fixed\').remove()" class="rounded-lg border-0 px-4 py-2 text-sm font-bold" style="background:var(--color-primary,#1B3A2A);color:#F7F1DE;cursor:pointer">Close</button></div></div>', status_code=200)
    return render(request, "partials/payment_modal.html", db, {
        "invoice": invoice, "methods": _payment_methods(db),
        "idempotency_key": secrets.token_urlsafe(32),
    }, 200)


@app.post("/invoices/{invoice_id}/collect")
def collect_invoice(
    request: Request, invoice_id: int, amount: str = Form("0"), method: str = Form("Cash"),
    idempotency_key: str = Form(""), csrf_token: str = Form(""), db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    check_csrf(request, csrf_token)
    invoice = db.scalar(select(Invoice).options(selectinload(Invoice.guest), selectinload(Invoice.room)).where(Invoice.id == invoice_id).with_for_update())
    if not invoice:
        raise HTTPException(404, "Receipt not found.")
    if idempotency_key and db.scalar(select(Payment).where(Payment.idempotency_key == idempotency_key)):
        return RedirectResponse(toast_url("/payments", "Payment was already recorded.", "info"), status_code=303)
    if invoice.status not in {"issued", "partial", "paid"}:
        raise HTTPException(409, "Only issued receipts can receive payments.")
    if invoice.balance <= 0:
        raise HTTPException(409, "This receipt has no outstanding balance.")
    if method not in _payment_methods(db):
        raise HTTPException(422, "Choose a valid payment method.")
    try:
        value = Decimal(amount)
        # Never derive this key from amount/method: two legitimate instalments can
        # have the same value. Forms supply a per-submit random key; older
        # clients get a fresh key rather than a permanent amount-based key.
        key = (idempotency_key or secrets.token_urlsafe(32)).strip()[:100]
        collect_payment(db, invoice, value, method, user.username, user.id, key)
        _audit(db, user, "payment.receive", "invoice", invoice.invoice_number,
               f"{value:.2f} received by {method}")
        db.commit()
        if request.headers.get("HX-Request") == "true":
            return Response(status_code=204, headers={
                "HX-Trigger": json.dumps({
                    "payment-saved": {},
                    "showToast": toast_event("Payment recorded successfully.", "success"),
                }),
                "HX-Redirect": toast_url("/payments", "Payment recorded successfully.", "success"),
            })
        return RedirectResponse(toast_url("/payments", "Payment recorded successfully.", "success"), status_code=303)
    except IntegrityError:
        db.rollback()
        # The unique index is the final guard when simultaneous retries race
        # the initial lookup above.
        if idempotency_key and db.scalar(select(Payment).where(Payment.idempotency_key == idempotency_key)):
            return RedirectResponse(toast_url("/payments", "Payment was already recorded.", "info"), status_code=303)
        raise HTTPException(409, "The payment changed while saving. Please refresh the receipt and try again.")
    except (InvalidOperation, ValueError) as exc:
        db.rollback()
        invoice = db.scalar(select(Invoice).options(selectinload(Invoice.guest), selectinload(Invoice.room)).where(Invoice.id == invoice_id))
        return render(request, "partials/payment_modal.html", db, {
            "invoice": invoice, "methods": _payment_methods(db), "error": str(exc),
            "amount_val": amount, "method_val": method,
            "idempotency_key": secrets.token_urlsafe(32),
        }, status_code=200)
    except Exception:
        db.rollback()
        _log.exception("Payment collection failed for receipt %s", invoice_id)
        if request.headers.get("HX-Request") == "true":
            return Response(
                '<div role="alert" class="rounded-xl border border-red-200 bg-red-50 p-3 text-sm font-semibold text-red-700">The payment could not be recorded. Please try again.</div>',
                status_code=200,
                headers={"HX-Trigger": json.dumps({"showToast": toast_event("The payment could not be recorded. Please try again.", "error")})},
            )
        return RedirectResponse(toast_url("/payments", "The payment could not be recorded. Please try again.", "error"), status_code=303)


@app.get("/payments", response_class=HTMLResponse)
def payments_page(
    request: Request, start: str = "", end: str = "", method: str = "All",
    invoice: str = "", db: Session = Depends(get_db),
):
    user_or_redirect(request, db)
    for label, value in (("start", start), ("end", end)):
        if value:
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError as exc:
                raise HTTPException(422, f"Enter a valid {label} date.") from exc
    if start and end and start > end:
        raise HTTPException(422, "Start date must not be after end date.")
    payment_methods = _payment_methods(db)
    if method != "All" and method not in payment_methods:
        raise HTTPException(422, "Choose a valid payment method.")

    payment_statement = select(Payment).outerjoin(
        Invoice, Payment.invoice_id == Invoice.id
    ).options(
        selectinload(Payment.invoice).selectinload(Invoice.guest),
        selectinload(Payment.invoice).selectinload(Invoice.room),
    )
    refund_statement = select(Refund, Invoice).outerjoin(
        Invoice, Refund.invoice_id == Invoice.id
    )
    if start:
        payment_statement = payment_statement.where(Payment.business_date >= start)
        refund_statement = refund_statement.where(Refund.business_date >= start)
    if end:
        payment_statement = payment_statement.where(Payment.business_date <= end)
        refund_statement = refund_statement.where(Refund.business_date <= end)
    if method != "All":
        payment_statement = payment_statement.where(Payment.method == method)
        refund_statement = refund_statement.where(Refund.method == method)
    if invoice.strip():
        term = f"%{invoice.strip()}%"
        match_invoice = or_(
            Payment.invoice_number.ilike(term), Invoice.invoice_number.ilike(term),
            Invoice.guest_name.ilike(term), Invoice.room_number.ilike(term),
        )
        payment_statement = payment_statement.where(match_invoice)
        refund_statement = refund_statement.where(or_(
            Refund.invoice_number.ilike(term), Invoice.invoice_number.ilike(term),
            Invoice.guest_name.ilike(term), Invoice.room_number.ilike(term),
        ))
    payments = [
        payment for payment in db.scalars(
            payment_statement.order_by(Payment.paid_at.desc(), Payment.id.desc()).limit(1000)
        ).all()
        if not _is_demo_invoice(payment.invoice)
    ][:300]
    advance_ids = [payment.id for payment in payments if payment.entry_type == "advance"]
    future_payment_by_payment_id = {}
    if advance_ids:
        future_payment_rows = db.scalars(select(FuturePayment).options(
            selectinload(FuturePayment.reservation).selectinload(Reservation.room),
            selectinload(FuturePayment.reservation).selectinload(Reservation.guest),
        ).where(FuturePayment.payment_id.in_(advance_ids))).all()
        future_payment_by_payment_id = {
            row.payment_id: row for row in future_payment_rows if row.payment_id is not None
        }
    refunds = [
        {"refund": row[0], "invoice": row[1]}
        for row in db.execute(
            refund_statement.order_by(Refund.refunded_at.desc(), Refund.id.desc()).limit(1000)
        ).all()
        if not _is_demo_invoice(row[1])
    ][:300]
    today = local_now().date().isoformat()
    month_start = (local_now().date() - timedelta(days=29)).isoformat()
    collected_today = sum(
        float(payment.amount) for payment in payments if payment.business_date == today
    )
    cash_today = sum(
        float(payment.amount) for payment in payments
        if payment.business_date == today and payment.method == "Cash"
    )
    refunds_today = sum(
        float(row["refund"].amount) for row in refunds
        if getattr(row["refund"], "business_date", None) == today
        and row["refund"].kind == "refund"
    )
    entries_today = sum(1 for payment in payments if payment.business_date == today)
    method_rows: dict[str, list[float]] = {}
    for payment in payments:
        if month_start <= (payment.business_date or "") <= today:
            bucket = method_rows.setdefault(payment.method, [0, 0.0])
            bucket[0] += 1
            bucket[1] += float(payment.amount)
    method_totals = [
        (name, int(values[0]), values[1])
        for name, values in sorted(method_rows.items(), key=lambda item: -item[1][1])
    ]
    return render(request, "payments.html", db,
                  {
                      "payments": payments, "refunds": refunds,
                      "future_payment_by_payment_id": future_payment_by_payment_id,
                      "start": start, "end": end, "method": method, "invoice_filter": invoice,
                      "payment_methods": payment_methods,
                      "collected_today": collected_today, "cash_today": cash_today,
                      "refunds_today": refunds_today,
                      "entries_today": entries_today,
                      "method_totals": method_totals,
                  })


@app.get("/payments/actions/{action}", response_class=HTMLResponse)
def payment_action_modal(request: Request, action: str, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can issue refunds or adjustments.")
    if action not in {"refund", "adjustment"}:
        raise HTTPException(404, "Payment action not found.")
    return render(request, "partials/payment_ledger_modal.html", db, {
        "action": action,
        "methods": _payment_methods(db),
        "reasons": REFUND_REASONS if action == "refund" else ADJUSTMENT_REASONS,
        "idempotency_key": secrets.token_urlsafe(32),
    })


@app.post("/payments/actions/{action}")
async def payment_action(request: Request, action: str, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can issue refunds or adjustments.")
    if action not in {"refund", "adjustment"}:
        raise HTTPException(404, "Payment action not found.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    methods = _payment_methods(db)
    reasons = REFUND_REASONS if action == "refund" else ADJUSTMENT_REASONS
    invoice_number = str(form.get("invoice_number", "")).strip()
    amount_text = str(form.get("amount", "")).strip()
    method = str(form.get("method", "Cash"))
    reason = str(form.get("reason", "")).strip()
    selected_reason = reason
    reason_note = str(form.get("reason_note", "")).strip()
    idempotency_key = str(form.get("idempotency_key", "")).strip()[:100]
    if idempotency_key and db.scalar(select(Refund.id).where(Refund.idempotency_key == idempotency_key)):
        if request.headers.get("HX-Request") == "true":
            return Response(status_code=204, headers={
                "HX-Trigger": json.dumps({
                    "payment-saved": {},
                    "showToast": toast_event("This ledger action was already recorded.", "info"),
                }),
                "HX-Redirect": toast_url("/payments", "This ledger action was already recorded.", "info"),
            })
        return RedirectResponse(toast_url("/payments", "This ledger action was already recorded.", "info"), status_code=303)
    try:
        try:
            raw_amount = Decimal(amount_text)
        except InvalidOperation as exc:
            raise ValueError("Enter a valid amount.") from exc
        if not raw_amount.is_finite() or abs(raw_amount) > Decimal("9999999999.99"):
            raise ValueError("Enter a valid amount within the supported range.")
        try:
            amount = raw_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise ValueError("Enter a valid amount with no more than two decimal places.") from exc
        if amount == 0:
            raise ValueError("Enter a non-zero amount.")
        if len(invoice_number) > 40:
            raise ValueError("Enter a valid receipt number.")
        if reason not in reasons:
            raise ValueError("Choose a reason for this ledger entry.")
        if reason == "Other (see note)":
            if not reason_note:
                raise ValueError("Add a short note for the selected reason.")
            reason = f"{reason}: {reason_note}"
        if len(reason) > 1000:
            raise ValueError("Reason must be 1,000 characters or fewer.")
        invoice_row = db.scalar(select(Invoice).where(
            Invoice.invoice_number == invoice_number,
            Invoice.status.in_(("issued", "partial", "paid")),
        ).with_for_update())
        if invoice_row is None:
            raise ValueError("The receipt was not found or is not eligible for ledger changes.")
        if action == "refund":
            if amount <= 0:
                raise ValueError("A refund amount must be greater than zero.")
            if method not in methods:
                raise ValueError("Choose a valid refund method.")
            paid = Decimal(str(invoice_row.paid_amount)).quantize(Decimal("0.01"))
            balance = Decimal(str(invoice_row.balance)).quantize(Decimal("0.01"))
            if amount > paid:
                raise ValueError("Refund cannot exceed the amount collected on this receipt.")
            invoice_row.paid_amount = paid - amount
            invoice_row.balance = balance + amount
            ledger_method = method
            audit_action = "payment.refund"
        else:
            if amount > Decimal(str(invoice_row.balance)).quantize(Decimal("0.01")):
                raise ValueError("A credit adjustment cannot exceed the outstanding balance.")
            new_balance = Decimal(str(invoice_row.balance)).quantize(Decimal("0.01")) - amount
            if new_balance < 0 or new_balance > Decimal("9999999999.99"):
                raise ValueError("The adjustment would create an invalid receipt balance.")
            invoice_row.balance = new_balance
            ledger_method = "Adjustment"
            audit_action = "payment.adjustment"
        invoice_row.status = (
            "paid" if invoice_row.balance == 0
            else "partial" if invoice_row.paid_amount > 0
            else "issued"
        )
        now = local_now()
        db.add(Refund(
            invoice_id=invoice_row.id, invoice_number=invoice_row.invoice_number,
            kind=action, method=ledger_method, amount=amount,
            reason=reason, refunded_at=now.astimezone(timezone.utc).replace(tzinfo=None),
            business_date=now.date().isoformat(),
            created_at=now.astimezone(timezone.utc).replace(tzinfo=None),
            user_id=user.id,
            idempotency_key=idempotency_key or None,
        ))
        _audit(db, user, audit_action, "invoice", invoice_row.invoice_number,
               f"{amount:.2f} {action}: {reason}")
        db.commit()
        if request.headers.get("HX-Request") == "true":
            return Response(status_code=204, headers={
                "HX-Trigger": json.dumps({
                    "payment-saved": {},
                    "showToast": toast_event("Payment recorded successfully.", "success"),
                }),
                "HX-Redirect": toast_url("/payments", "Payment recorded successfully.", "success"),
            })
        return RedirectResponse(toast_url("/payments", "Payment recorded successfully.", "success"), status_code=303)
    except ValueError as exc:
        db.rollback()
        return render(request, "partials/payment_ledger_modal.html", db, {
            "action": action, "methods": methods, "reasons": reasons,
            "error": str(exc), "invoice_number_val": invoice_number,
            "amount_val": amount_text, "method_val": method,
            "reason_val": selected_reason, "reason_note_val": reason_note,
            "idempotency_key": idempotency_key or secrets.token_urlsafe(32),
        }, status_code=200)
    except IntegrityError as exc:
        db.rollback()
        if idempotency_key and db.scalar(select(Refund.id).where(Refund.idempotency_key == idempotency_key)):
            if request.headers.get("HX-Request") == "true":
                return Response(status_code=204, headers={
                    "HX-Trigger": json.dumps({
                        "payment-saved": {},
                        "showToast": toast_event("This ledger action was already recorded.", "info"),
                    }),
                    "HX-Redirect": toast_url("/payments", "This ledger action was already recorded.", "info"),
                })
            return RedirectResponse(toast_url("/payments", "This ledger action was already recorded.", "info"), status_code=303)
        raise HTTPException(409, "The ledger changed while saving. Refresh and try again.") from exc
    except Exception:
        db.rollback()
        _log.exception("Ledger payment action failed for receipt %s", invoice_number)
        if request.headers.get("HX-Request") == "true":
            return Response(
                '<div role="alert" class="rounded-xl border border-red-200 bg-red-50 p-3 text-sm font-semibold text-red-700">The transaction could not be completed. Please try again.</div>',
                status_code=200,
                headers={"HX-Trigger": json.dumps({"showToast": toast_event("The transaction could not be completed. Please try again.", "error")})},
            )
        return RedirectResponse(toast_url("/payments", "The transaction could not be completed. Please try again.", "error"), status_code=303)


def _report_dates(preset: str, start: str, end: str) -> tuple[str, str]:
    today = local_now().date()
    if preset == "today":
        first = last = today
    elif preset == "yesterday":
        first = last = today - timedelta(days=1)
    elif preset == "week":
        first, last = today - timedelta(days=today.weekday()), today
    elif preset == "month":
        first, last = today.replace(day=1), today
    elif preset == "last30":
        first, last = today - timedelta(days=29), today
    else:
        first = date.fromisoformat(start) if start else today
        last = date.fromisoformat(end) if end else today
    reporting.validate_period(first.isoformat(), last.isoformat())
    return first.isoformat(), last.isoformat()


def _report_options(db: Session) -> dict:
    return {
        "employees": db.scalars(select(Invoice.prepared_by).where(
            Invoice.prepared_by != ""
        ).distinct().order_by(Invoice.prepared_by)).all(),
        "methods": _payment_methods(db),
        "rooms": db.scalars(select(Room.number).where(
            Room.active.is_(True)
        ).order_by(Room.number)).all(),
    }


def _report_query_data(
    db: Session,
    report_key: str,
    start: str,
    end: str,
    employee: str,
    payment_method: str,
    transaction_type: str,
    room_no: str,
    invoice_no: str,
) -> tuple[dict, dict]:
    first, last = reporting.validate_period(start, end)
    filters = {
        "employee": employee,
        "payment_method": payment_method,
        "transaction_type": transaction_type,
        "room_no": room_no.strip(),
        "invoice_no": invoice_no.strip(),
    }
    report = reporting.build_report(db, report_key, first.isoformat(), last.isoformat(), filters)
    return report, filters


@app.post("/reports/excel", response_class=HTMLResponse)
async def analyze_excel_report(
    request: Request,
    file: UploadFile = File(...),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user_or_redirect(request, db)
    check_csrf(request, csrf_token)
    filename = (file.filename or "").strip()
    content = bytearray()
    while chunk := await file.read(1024 * 1024):
        content.extend(chunk)
        if len(content) > excel_analysis.MAX_FILE_BYTES:
            return render(request, "excel_analysis.html", db, {
                "active_page": "analysis",
                "filename": filename,
                "error": "That file is larger than 10 MB. Upload a smaller workbook.",
                "server_toast": toast_event("That workbook is larger than 10 MB.", "error"),
            }, status_code=413)
    try:
        analysis = excel_analysis.analyze(bytes(content), filename)
    except ValueError as exc:
        return render(request, "excel_analysis.html", db, {
            "active_page": "analysis",
            "filename": filename,
            "error": str(exc),
            "server_toast": toast_event(str(exc), "error"),
        }, status_code=422)
    return render(request, "excel_analysis.html", db, {
        "active_page": "analysis",
        "analysis": analysis,
        "filename": filename,
        "server_toast": toast_event(
            f"Workbook analysed — {analysis['row_count']} rows.", "success"
        ),
    })


@app.post("/reports/daily/generate")
def generate_daily_close(
    request: Request,
    business_date: str = Form(""),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can generate daily-close reports.")
    check_csrf(request, csrf_token)
    day = business_date.strip() or (local_now().date() - timedelta(days=1)).isoformat()
    try:
        report = daily_closing.generate_report(
            db,
            day,
            generated_by=user.full_name or user.username,
            user_id=user.id,
        )
        db.commit()
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc
    generated = report.status == "generated"
    message = (
        "Daily closing report generated."
        if generated else
        "Daily closing report generation failed. Open the report details and check the recorded error."
    )
    return RedirectResponse(
        toast_url(
            f"/analysis?daily_status={report.status}", message,
            "success" if generated else "error",
        ),
        status_code=303,
    )


@app.post("/reports/daily/{report_id}/regenerate")
def regenerate_daily_close(
    request: Request,
    report_id: int,
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can regenerate daily-close reports.")
    check_csrf(request, csrf_token)
    selected = db.get(DailyReport, report_id)
    if selected is None:
        raise HTTPException(404, "Daily-close report not found.")
    previous = db.scalar(
        select(DailyReport)
        .where(DailyReport.business_date == selected.business_date)
        .order_by(DailyReport.version.desc())
        .limit(1)
    )
    if previous is None:
        raise HTTPException(404, "Daily-close report not found.")
    try:
        report = daily_closing.regenerate_report(db, previous, user=user)
        db.commit()
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc
    generated = report.status == "generated"
    message = (
        "Daily closing report regenerated."
        if generated else
        "Daily closing report regeneration failed. The previous report remains available."
    )
    return RedirectResponse(
        toast_url(
            f"/analysis?daily_status={report.status}", message,
            "success" if generated else "error",
        ),
        status_code=303,
    )


@app.get("/reports/daily/{report_id}/download")
def download_daily_close(
    request: Request, report_id: int, db: Session = Depends(get_db)
):
    user_or_redirect(request, db)
    report = db.get(DailyReport, report_id)
    if report is None or report.status not in {"generated", "superseded"}:
        raise HTTPException(404, "Generated daily-close report not found.")
    try:
        path = daily_closing.report_file_path(report)
    except ValueError as exc:
        raise HTTPException(404, "Daily-close PDF is not available.") from exc
    if not path.is_file():
        raise HTTPException(404, "Daily-close PDF is not available on the server.")
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=path.name,
    )


def _report_export_response(
    request: Request,
    report: str,
    start: str,
    end: str,
    employee: str,
    payment_method: str,
    transaction_type: str,
    room_no: str,
    invoice_no: str,
    db: Session,
) -> dict:
    user_or_redirect(request, db)
    try:
        report_data, _ = _report_query_data(
            db, report, start, end, employee, payment_method,
            transaction_type, room_no, invoice_no,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return report_data


@app.get("/reports/export.csv")
def reports_export_csv(
    request: Request, report: str = "daily_sales", start: str = "",
    end: str = "", employee: str = "All", payment_method: str = "All",
    transaction_type: str = "All", room_no: str = "", invoice_no: str = "",
    db: Session = Depends(get_db),
):
    report_data = _report_export_response(
        request, report, start, end, employee, payment_method,
        transaction_type, room_no, invoice_no, db,
    )
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([label for _key, label in report_data["columns"]])
    for row in report_data["rows"]:
        writer.writerow([
            "'" + str(row.get(key, "")) if isinstance(row.get(key), str)
            and row.get(key, "").startswith(("=", "+", "-", "@"))
            else row.get(key, "")
            for key, _label in report_data["columns"]
        ])
    filename = f"arati-{report}-{start}_{end}.csv"
    return Response(
        output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/reports/export.xlsx")
def reports_export_excel(
    request: Request, report: str = "daily_sales", start: str = "",
    end: str = "", employee: str = "All", payment_method: str = "All",
    transaction_type: str = "All", room_no: str = "", invoice_no: str = "",
    db: Session = Depends(get_db),
):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    report_data = _report_export_response(
        request, report, start, end, employee, payment_method,
        transaction_type, room_no, invoice_no, db,
    )
    workbook = Workbook()
    sheet = workbook.active
    if sheet is None:
        raise HTTPException(500, "Could not create the report worksheet.")
    sheet.title = report_data["title"][:31] or "Report"

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1B3A2A", end_color="1B3A2A", fill_type="solid")
    total_font = Font(bold=True)

    hotel_name = _billing_settings(db).get("hotel_name", "Arati Hotel")
    sheet.append([hotel_name])
    sheet.append([report_data["title"]])
    sheet.append([f"Business dates {start} to {end}"])
    sheet.append([])
    header_row = sheet.max_row + 1
    sheet.append(
        [label for _key, label in report_data["columns"]]
    )
    for cell in sheet[header_row]:
        cell.font = header_font
        cell.fill = header_fill

    money_keys = {
        "gross_sales", "net_sales", "discount", "tax", "service_charge",
        "collected", "outstanding", "subtotal", "total", "paid", "balance",
        "amount", "revenue", "rate",
    }
    count_keys = {"invoices", "entries", "transactions", "nights"}

    for row in report_data["rows"]:
        values = []
        for key, _label in report_data["columns"]:
            value = row.get(key, "")
            if value is None:
                value = ""
            elif key in money_keys and isinstance(value, (int, float)):
                value = round(float(value), 2)
            elif key in count_keys and isinstance(value, (int, float)):
                value = int(value)
            values.append(value)
        sheet.append(values)

    total_values = []
    for index, (key, _label) in enumerate(report_data["columns"], start=1):
        value = report_data["totals"].get(key)
        if index == 1 and value is None:
            value = "TOTAL"
        elif key in money_keys and isinstance(value, (int, float)):
            value = round(float(value), 2)
        total_values.append("" if value is None else value)
    if any(v not in ("", None) for v in total_values[1:]):
        sheet.append(total_values)
        for cell in sheet[sheet.max_row]:
            cell.font = total_font

    by_method = report_data["totals"].get("by_method")
    if isinstance(by_method, dict) and by_method:
        sheet.append([])
        method_header_row = sheet.max_row + 1
        sheet.append(["Payment method breakdown"])
        for cell in sheet[method_header_row]:
            cell.font = total_font
        for method, amount in sorted(by_method.items()):
            sheet.append([method, round(float(amount), 2)])

    formulas = report_data.get("formulas") or []
    if formulas:
        sheet.append([])
        formulas_header_row = sheet.max_row + 1
        sheet.append(["Formulas / notes"])
        for cell in sheet[formulas_header_row]:
            cell.font = total_font
        for formula in formulas:
            sheet.append([formula])

    for index, (_key, _label) in enumerate(report_data["columns"], start=1):
        width = 12
        column_cells = sheet[get_column_letter(index)]
        for cell in column_cells:
            text = "" if cell.value is None else str(cell.value)
            width = max(width, len(text) + 2)
            if width > 40:
                width = 40
        column_letter = get_column_letter(index)
        sheet.column_dimensions[column_letter].width = width

    out = io.BytesIO()
    workbook.save(out)
    data = out.getvalue()
    filename = f"arati-{report}-{start}_{end}.xlsx"
    return Response(
        data,
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/reports/export.pdf")
def reports_export_pdf(
    request: Request, report: str = "daily_sales", start: str = "",
    end: str = "", employee: str = "All", payment_method: str = "All",
    transaction_type: str = "All", room_no: str = "", invoice_no: str = "",
    db: Session = Depends(get_db),
):
    report_data = _report_export_response(
        request, report, start, end, employee, payment_method,
        transaction_type, room_no, invoice_no, db,
    )
    html = templates.get_template("report_print.html").render(
        request=request, report=report_data, hotel_settings=_billing_settings(db),
        money=money,
    )
    from weasyprint import HTML

    pdf = HTML(string=html, base_url=str(ROOT)).write_pdf()
    _save_pdf_copy(pdf, "daily-reports", f"arati-{report}-{start}_{end}.pdf")
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="arati-{report}-{start}_{end}.pdf"',
    })


def _short_bucket(label: str) -> str:
    """Shorten an ISO day/week/month bucket label for a chart axis."""
    try:
        if len(label) == 10 and label[4] == "-" and label[7] == "-":
            return date.fromisoformat(label).strftime("%d %b")
        if len(label) == 7 and label[4] == "-":
            return date.fromisoformat(f"{label}-01").strftime("%b")
    except ValueError:
        return label
    if "-W" in label:
        return "W" + label.split("-W", 1)[1]
    return label


def _short_points(points: list[dict]) -> list[dict]:
    return [{"label": _short_bucket(point["label"]), "value": point["value"]} for point in points]


def _trend_geometry(points: list[dict], width: int = 600, height: int = 180) -> dict:
    """Lay trend points out as an SVG area chart with an axis row below it."""
    if not points:
        return {"line": "", "area": "", "marks": [], "labels": [], "height": height, "count": 0}
    peak = max(point["value"] for point in points) or 1.0
    step = width / (len(points) - 1) if len(points) > 1 else 0.0
    marks = []
    for index, point in enumerate(points):
        x = width / 2 if len(points) == 1 else index * step
        marks.append({
            "x": round(x, 1),
            # Keep the tallest point clear of the top edge so its dot is not clipped.
            "y": round(height - (point["value"] / peak) * (height - 12) - 6, 1),
            "label": point["label"],
            "value": point["value"],
            "show": len(points) <= 12 or index == len(points) - 1,
        })
    line = "M" + " L".join(f"{mark['x']},{mark['y']}" for mark in marks)
    area = f"{line} L{marks[-1]['x']},{height} L{marks[0]['x']},{height} Z"
    every = max(1, -(-len(marks) // 8))
    labels = [
        {
            "x": mark["x"],
            "label": mark["label"],
            "anchor": (
                "start" if index == 0 and len(marks) > 1
                else "end" if index == len(marks) - 1 and len(marks) > 1
                else "middle"
            ),
        }
        for index, mark in enumerate(marks)
        if index % every == 0 or index == len(marks) - 1
    ]
    return {
        "line": line, "area": area, "marks": marks, "labels": labels,
        "height": height, "count": len(points),
    }


_MIX_COLORS = ("#1B3A2A", "#7D9B7A", "#D4A017", "#A3B89F", "#D4C08A", "#5A6B58", "#8A6A14")


def _mix_geometry(points: list[dict], limit: int = 6) -> dict:
    """Turn chart points into donut segments plus a legend."""
    rows = sorted((point for point in points if point["value"] > 0), key=lambda item: (-item["value"], item["label"]))
    if not rows:
        return {"segments": [], "legend": [], "total": 0.0}
    total = sum(point["value"] for point in rows)
    if len(rows) > limit:
        rows = rows[:limit - 1] + [{
            "label": "Other methods",
            "value": round(sum(point["value"] for point in rows[limit - 1:]), 2),
        }]
    segments, legend = [], []
    offset = 0.0
    for index, row in enumerate(rows):
        share = row["value"] / total * 100
        color = _MIX_COLORS[index % len(_MIX_COLORS)]
        segments.append({"label": row["label"], "color": color, "share": round(share, 2), "offset": round(-offset, 2)})
        legend.append({"label": row["label"], "color": color, "value": row["value"], "share": share})
        offset += share
    return {"segments": segments, "legend": legend, "total": total}


def _paired_bars(sales_points: list[dict], collection_points: list[dict], limit: int = 12) -> list[dict]:
    """Pair sales and collections per bucket for the grouped bar chart."""
    sales = {point["label"]: point["value"] for point in sales_points}
    collections = {point["label"]: point["value"] for point in collection_points}
    labels = sorted(set(sales) | set(collections))[-limit:]
    if not labels:
        return []
    peak = max(
        [sales.get(label, 0.0) for label in labels] + [collections.get(label, 0.0) for label in labels]
    ) or 1.0
    return [{
        "label": label,
        "sales": sales.get(label, 0.0),
        "collections": collections.get(label, 0.0),
        "sales_height": round(sales.get(label, 0.0) / peak * 100, 1),
        "collection_height": round(collections.get(label, 0.0) / peak * 100, 1),
    } for label in labels]


@app.get("/analysis", response_class=HTMLResponse)
def analysis_page(
    request: Request, start: str = "", end: str = "", bucket: str = "day",
    compare: str = "", compare_start: str = "", compare_end: str = "",
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can view Sales Analysis.")
    today = local_now().date()
    start = start or today.isoformat()
    end = end or today.isoformat()
    try:
        if compare == "1" and not (compare_start or compare_end):
            first, last = reporting.validate_period(start, end)
            period_days = (last - first).days + 1
            compare_end = (first - timedelta(days=1)).isoformat()
            compare_start = (first - timedelta(days=period_days)).isoformat()
        result = reporting.analysis_data(
            db, start, end, bucket, compare_start, compare_end
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    charts = {chart["key"]: chart for chart in result["charts"]}
    sales_points = _short_points(charts["sales"]["points"])
    collection_points = _short_points(charts["collections"]["points"])
    today_iso = today.isoformat()
    yesterday = (today - timedelta(days=1)).isoformat()
    daily_reports = daily_closing.list_reports(db)
    for entry in daily_reports:
        try:
            entry.totals = json.loads(entry.totals_json or "{}")
        except (TypeError, ValueError):
            entry.totals = {}
    return render(request, "analysis.html", db, {
        "active_page": "analysis",
        "analysis": result,
        "metrics": {metric["key"]: metric for metric in result["metrics"]},
        "changes": {
            row["key"]: row
            for row in (result.get("comparison") or {}).get("rows", [])
        },
        "charts": charts,
        "trend": _trend_geometry(sales_points),
        "mix": _mix_geometry(charts["methods"]["points"]),
        "bars": _paired_bars(sales_points, collection_points),
        "start": start,
        "end": end,
        "bucket": bucket,
        "compare": compare == "1",
        "compare_start": compare_start,
        "compare_end": compare_end,
        "daily_reports": daily_reports,
        "scheduler_runs": daily_closing.list_runs(db),
        "daily_report_date": yesterday,
        "daily_preview": [
            {"label": "Yesterday", "date": yesterday, "sales": reporting.dashboard_cards(db, yesterday).get("gross_sales", 0)},
            {"label": "Today", "date": today_iso, "sales": reporting.dashboard_cards(db, today_iso).get("gross_sales", 0)},
        ],
        "daily_status": request.query_params.get("daily_status", ""),
    })


# --- day-wise calendar ------------------------------------------------------


def _calendar_bins(db: Session, range_start_iso: str, range_end_iso: str, month_start: date, month_end: date) -> dict:
    """Per-business-day totals for a calendar range (covers adjacent days)."""
    empty_value = {
        "invoices": 0, "sales": 0.0, "payments": 0.0, "payment_count": 0,
        "checkins": 0, "checkouts": 0, "bookings": 0, "orders": 0, "guests": 0,
        "rooms": 0, "grocery": 0.0, "salary": 0.0, "other_expenses": 0.0,
        "expenses": 0.0, "grocery_count": 0, "salary_count": 0, "expense_count": 0,
    }
    bins = {}
    cur = month_start
    while cur <= month_end:
        bins[cur.isoformat()] = dict(empty_value)
        cur += timedelta(days=1)

    calendar_invoices = db.scalars(
        select(Invoice).options(selectinload(Invoice.guest), selectinload(Invoice.room)).where(
            Invoice.bill_date >= range_start_iso,
            Invoice.bill_date <= range_end_iso,
            Invoice.status != "void",
            Invoice.is_draft.is_(False),
        )
    ).all()
    for invoice in calendar_invoices:
        if _is_demo_invoice(invoice) or invoice.bill_date not in bins:
            continue
        bins[invoice.bill_date]["invoices"] += 1
        bins[invoice.bill_date]["sales"] = round(
            bins[invoice.bill_date]["sales"] + float(invoice.total or 0), 2,
        )
    for day_iso, count, total in db.execute(
        select(Payment.business_date, func.count(Payment.id), func.coalesce(func.sum(Payment.amount), 0.0))
        .where(Payment.business_date >= range_start_iso, Payment.business_date <= range_end_iso)
        .group_by(Payment.business_date)
    ).all():
        if day_iso in bins:
            bins[day_iso]["payments"] = float(total)
            bins[day_iso]["payment_count"] = int(count)
    # Include older ledger rows that predate business_date population.
    legacy_start_dt = business_window(month_start)[0]
    legacy_end_dt = business_window(month_end + timedelta(days=1))[0]
    for payment in db.scalars(select(Payment).where(
        Payment.business_date == "", Payment.paid_at >= legacy_start_dt,
        Payment.paid_at < legacy_end_dt,
    )).all():
        day_iso = _business_date(payment.paid_at).isoformat() if payment.paid_at else ""
        if day_iso in bins:
            bins[day_iso]["payments"] = round(
                bins[day_iso]["payments"] + float(payment.amount or 0), 2,
            )
            bins[day_iso]["payment_count"] += 1
    # Include all three expense sources used by the accounting sheet. Grocery
    # and salary rows live in their own tables, separate from manual expenses.
    for model, amount_key, count_key in (
        (models.GroceryEntry, "grocery", "grocery_count"),
        (models.SalaryEntry, "salary", "salary_count"),
        (models.Expense, "other_expenses", "expense_count"),
    ):
        for day_iso, count, total in db.execute(
            select(model.business_date, func.count(model.id),
                   func.coalesce(func.sum(model.amount), 0.0))
            .where(model.business_date >= range_start_iso,
                   model.business_date <= range_end_iso)
            .group_by(model.business_date)
        ).all():
            if day_iso in bins:
                bins[day_iso][amount_key] = float(total or 0)
                bins[day_iso][count_key] = int(count)
    for values in bins.values():
        values["expenses"] = round(
            values["grocery"] + values["salary"] + values["other_expenses"], 2,
        )

    for day_iso, count in db.execute(
        select(Reservation.business_date, func.count(Reservation.id))
        .where(Reservation.business_date >= range_start_iso, Reservation.business_date <= range_end_iso)
        .group_by(Reservation.business_date)
    ).all():
        if day_iso in bins:
            bins[day_iso]["bookings"] = int(count)
    for day_iso, count in db.execute(
        select(Stay.business_date, func.count(Stay.id))
        .where(Stay.business_date >= range_start_iso, Stay.business_date <= range_end_iso)
        .group_by(Stay.business_date)
    ).all():
        if day_iso in bins:
            bins[day_iso]["checkins"] = int(count)
    range_start_dt = business_window(month_start)[0]
    range_end_dt = business_window(month_end + timedelta(days=1))[0]
    for stay in db.scalars(
        select(Stay.check_out).where(Stay.check_out >= range_start_dt, Stay.check_out < range_end_dt)
    ).all():
        day_iso = _business_date(stay).isoformat()
        if day_iso in bins:
            bins[day_iso]["checkouts"] += 1
    for day_iso, count in db.execute(
        select(Order.business_date, func.count(Order.id))
        .where(Order.business_date >= range_start_iso, Order.business_date <= range_end_iso)
        .group_by(Order.business_date)
    ).all():
        if day_iso in bins:
            bins[day_iso]["orders"] = int(count)
    guest_start_dt = range_start_dt
    guest_end_dt = range_end_dt
    for created_at in db.scalars(
        select(Guest.created_at).where(Guest.created_at >= guest_start_dt, Guest.created_at < guest_end_dt)
    ).all():
        if created_at is None:
            continue
        day_iso = _business_date(created_at).isoformat()
        if day_iso in bins:
            bins[day_iso]["guests"] += 1

    room_sets: dict[str, set[int]] = {iso: set() for iso in bins}
    for stay in db.scalars(
        select(Stay).where(
            Stay.check_in < range_end_dt,
            or_(Stay.check_out.is_(None), Stay.check_out >= range_start_dt),
            Stay.status.in_(("checked_in", "checked_out")),
        )
    ).all():
        first = max(_business_date(stay.check_in), month_start)
        last = min(_business_date(stay.check_out) if stay.check_out else month_end, month_end)
        day = first
        while day <= last:
            key = day.isoformat()
            if key in room_sets:
                room_sets[key].add(stay.room_id)
            day += timedelta(days=1)
    for key, room_ids in room_sets.items():
        bins[key]["rooms"] = len(room_ids)
    return bins


def month_start_utc(day: date) -> datetime:
    return business_window(day)[0]


def month_end_utc(day: date) -> datetime:
    next_month = _first_of_next(day)
    return business_window(next_month)[0]


def _first_of_next(day: date) -> date:
    if day.month == 12:
        return date(day.year + 1, 1, 1)
    return date(day.year, day.month + 1, 1)


@app.get("/calendar", response_class=HTMLResponse)
def calendar_page(
    request: Request, month: str = Query(""), day: str = Query("", alias="date"),
    db: Session = Depends(get_db),
):
    """The hotel's day book: a month grid where every day carries its own
    sales, collections, arrivals, departures, bookings, orders and new
    customers. Clicking any day opens every record stored on that date."""
    user_or_redirect(request, db)
    today = local_now().date()
    if month:
        try:
            month_date = datetime.fromisoformat(month + "-01").date()
        except ValueError as exc:
            raise HTTPException(422, "Choose a valid month (YYYY-MM).") from exc
    else:
        month_date = today.replace(day=1)
    day_param = day
    selected = None
    if day_param:
        try:
            candidate = datetime.fromisoformat(day_param).date()
        except ValueError as exc:
            raise HTTPException(422, "Choose a valid day (YYYY-MM-DD).") from exc
        if candidate.year == month_date.year and candidate.month == month_date.month:
            selected = candidate
        else:
            selected = None
    if selected is None:
        selected = today if (today.year == month_date.year and today.month == month_date.month) else month_date

    import calendar as _cal
    _cal.setfirstweekday(_cal.MONDAY)
    last_day = _cal.monthrange(month_date.year, month_date.month)[1]
    month_first = month_date.replace(day=1)
    month_last = month_date.replace(day=last_day)
    grid_start = month_first - timedelta(days=(month_first.weekday()))
    grid_end = month_last + timedelta(days=(6 - month_last.weekday()))
    bins = _calendar_bins(db, grid_start.strftime("%Y-%m-%d"), grid_end.strftime("%Y-%m-%d"), grid_start, grid_end)

    day_iso = selected.isoformat()
    day_invoice_candidates = db.scalars(
        select(Invoice).options(selectinload(Invoice.guest), selectinload(Invoice.room))
        .where(
            Invoice.bill_date == day_iso,
            Invoice.status != "void",
            Invoice.is_draft.is_(False),
        ).order_by(Invoice.issue_date, Invoice.id)
    ).all()
    day_invoices = [invoice for invoice in day_invoice_candidates if not _is_demo_invoice(invoice)]
    selected_start_dt, selected_end_dt = business_window(selected)
    day_payments = db.scalars(
        select(Payment).where(or_(
            Payment.business_date == day_iso,
            and_(Payment.business_date == "", Payment.paid_at >= selected_start_dt,
                 Payment.paid_at < selected_end_dt),
        )).order_by(Payment.paid_at, Payment.id)
    ).all()
    day_refunds = db.scalars(
        select(Refund).where(Refund.business_date == day_iso).order_by(Refund.refunded_at)
    ).all()
    day_checkins = db.scalars(
        select(Stay).options(selectinload(Stay.guest), selectinload(Stay.room))
        .where(Stay.business_date == day_iso).order_by(Stay.check_in, Stay.id)
    ).all()
    checked_out_this_month = db.scalars(
        select(Stay).options(selectinload(Stay.guest), selectinload(Stay.room))
        .where(Stay.check_out >= month_start_utc(month_date), Stay.check_out < month_end_utc(month_date))
    ).all()
    day_checkouts = [s for s in checked_out_this_month if _business_date(s.check_out) == selected]
    day_reservations = db.scalars(
        select(Reservation).options(selectinload(Reservation.room), selectinload(Reservation.guest))
        .where(Reservation.business_date == day_iso)
        .order_by(Reservation.check_in, Reservation.id)
    ).all()
    day_orders = db.scalars(
        select(Order).options(selectinload(Order.items))
        .where(Order.business_date == day_iso).order_by(Order.created_at, Order.id)
    ).all()
    start_d, end_d = selected_start_dt, selected_end_dt
    day_guests = db.scalars(
        select(Guest).where(Guest.created_at >= start_d, Guest.created_at < end_d)
    ).all()
    day_charges = db.execute(
        select(func.count(RoomCharge.id), func.coalesce(func.sum(RoomCharge.amount), 0.0))
        .where(RoomCharge.charge_date == day_iso)
    ).one()
    day_groceries = db.scalars(
        select(models.GroceryEntry).where(models.GroceryEntry.business_date == day_iso)
        .order_by(models.GroceryEntry.id)
    ).all()
    day_salaries = db.scalars(
        select(models.SalaryEntry).where(models.SalaryEntry.business_date == day_iso)
        .order_by(models.SalaryEntry.id)
    ).all()
    day_expenses = db.scalars(
        select(models.Expense).options(selectinload(models.Expense.category))
        .where(models.Expense.business_date == day_iso).order_by(models.Expense.id)
    ).all()
    day_grocery_total = sum((float(row.amount or 0) for row in day_groceries), 0.0)
    day_salary_total = sum((float(row.amount or 0) for row in day_salaries), 0.0)
    day_other_expense_total = sum((float(row.amount or 0) for row in day_expenses), 0.0)
    day_expense_total = round(day_grocery_total + day_salary_total + day_other_expense_total, 2)

    prev_month = (month_date - timedelta(days=1)).replace(day=1)
    today_iso = local_now().date().isoformat()
    return render(request, "calendar.html", db, {
        "month": month_date, "grid": bins_to_grid(month_date, bins),
        "selected": selected, "selected_iso": day_iso,
        "prev_month": prev_month.strftime("%Y-%m"),
        "next_month": _first_of_next(month_date).strftime("%Y-%m"),
        "today_iso": today_iso,
        "day_invoices": day_invoices, "day_payments": day_payments,
        "day_refunds": day_refunds, "day_checkins": day_checkins,
        "day_checkouts": day_checkouts, "day_reservations": day_reservations,
        "day_orders": day_orders, "day_guests": day_guests,
        "day_charges_count": int(day_charges[0]), "day_charges_total": float(day_charges[1]),
        "day_groceries": day_groceries, "day_salaries": day_salaries,
        "day_expenses": day_expenses, "day_grocery_total": day_grocery_total,
        "day_salary_total": day_salary_total, "day_other_expense_total": day_other_expense_total,
        "day_expense_total": day_expense_total,
        "day_sales": sum(float(inv.total) for inv in day_invoices),
        "day_collected": sum(float(p.amount) for p in day_payments),
    })


def bins_to_grid(month_date: date, bins: dict) -> list[list[dict]]:
    """Weeks of the month as cells carrying that day's aggregated figures (Mon start)."""
    import calendar as _calendar
    _calendar.setfirstweekday(_calendar.MONDAY)
    last_day = _calendar.monthrange(month_date.year, month_date.month)[1]
    month_first = month_date.replace(day=1)
    month_last = month_date.replace(day=last_day)
    grid_start = month_first - timedelta(days=month_first.weekday())
    grid_end = month_last + timedelta(days=6 - month_last.weekday())
    rows = []
    cur = grid_start
    empty = {
        "invoices": 0, "sales": 0.0, "payments": 0.0, "payment_count": 0,
        "checkins": 0, "checkouts": 0, "bookings": 0, "orders": 0, "guests": 0,
        "rooms": 0, "grocery": 0.0, "salary": 0.0, "other_expenses": 0.0,
        "expenses": 0.0, "grocery_count": 0, "salary_count": 0, "expense_count": 0,
    }
    while cur <= grid_end:
        week_row = []
        for _ in range(7):
            cell_date = cur
            week_row.append({"date": cell_date, "iso": cell_date.isoformat(),
                             "other_month": cell_date.month != month_date.month,
                             **bins.get(cell_date.isoformat(), dict(empty))})
            cur += timedelta(days=1)
        rows.append(week_row)
    return rows


MENU_NOTES = {
    ("Breakfast Set", "Simple Breakfast"): "Egg Any style, Breads Tost, Butter/Jam, Fruits & Tea",
    ("Breakfast Set", "Organic Breakfast"): "Buckwheat Pancake with Aalu Matar, Boiled Egg, Fruits, Tea",
    ("Breakfast Set", "Indian Breakfast"): "Puri Sabji / Aalu Paratha, Curd, Egg, Fruits and Tea",
}


# ---------------------------------------------------------------------------
# Menu board (public /menu + admin /admin/menu)
# ---------------------------------------------------------------------------
# A guest-facing card grid kept deliberately separate from the billing catalog:
# cards carry a photo, slug, description and availability, while the catalog
# keeps driving KOTs and invoices. The board is seeded once from MENU_ITEMS.

_MENU_IMAGE_DIR = ROOT / "static" / "uploads" / "menu"
_MENU_MAX_UPLOAD_BYTES = 5 * 1024 * 1024

# Default card photo for the seeded menu, keyed by (category, item name).
# Files live in webapp/static/menu-photos/ and are copied from the hotel's
# asset folder. Items without an entry keep the fork-and-knife fallback.
MENU_ITEM_PHOTOS: dict[tuple[str, str], str] = {
    ("Breakfast Set", "Simple Breakfast"): "simple-breakfast.png",
    ("Breakfast Set", "Organic Breakfast"): "organic-breakfast.jpg",
    ("Breakfast Set", "Indian Breakfast"): "indian-breakfast.jpg",
    ("Chicken Momo", "Chicken Steam Momo"): "chicken-steam-momo.jpg",
    ("Chicken Momo", "Chicken Kothey Momo"): "chicken-kothey-momo.jpg",
    ("Chicken Momo", "Chicken Momo Plater"): "chicken-momo-platter.jpg",
    ("Chicken Momo", "Chicken Chilly Momo"): "chicken-chilly-momo.jpg",
    ("Chicken Momo", "Chicken Fried Momo"): "chicken-fried-momo.jpg",
    ("Chicken Momo", "Chicken Jhol Momo"): "chicken-jhol-momo.jpg",
    ("Chicken Momo", "Chicken Sizzler Momo"): "chicken-sizzler-momo.jpg",
    ("Chicken Momo", "Kodo ko Chicken Momo"): "kodo-chicken-momo.jpg",
    ("Chowmein / Noodles", "Chicken Chowmein/Noodles"): "chicken-chowmein.jpg",
    ("Chowmein / Noodles", "Egg Chowmein/Noodles"): "egg-chowmein.jpg",
    ("Chowmein / Noodles", "Mix Chowmein/Noodles"): "mix-chowmein.jpg",
    ("Chowmein / Noodles", "Veg Chowmein/Noodles"): "veg-chowmein.jpg",
    ("Cold Beverage", "Banana Lassi"): "banana-lassi.jpg",
    ("Cold Beverage", "Blue Lagoon"): "blue-lagoon.jpg",
    ("Cold Beverage", "Cold Coffee"): "cold-coffee.jpg",
    ("Cold Beverage", "Plain Lassi"): "plain-lassi.jpg",
    ("Cold Beverage", "Sweet Curd"): "sweet-curd.jpg",
    ("Cold Beverage", "Sweet Lassi"): "sweet-lassi.jpg",
    ("Cold Beverage", "Virgin Majito"): "virgin-mojito.jpg",
    ("Continental", "Chicken sizzler"): "chicken-sizzler.jpg",
    ("Continental", "Veg. Sizzler"): "veg-sizzler.jpg",
    ("Fried Rice", "Chicken Biryani"): "chicken-biryani.jpg",
    ("Fried Rice", "Egg Fried Rice"): "egg-fried-rice.webp",
    ("Fried Rice", "Mutton Biryani"): "mutton-biryani.jpg",
    ("Italian (Pizza / Pasta)", "Chicken pizza"): "chicken-pizza.jpg",
    ("Khaja Set", "Chicken Khaja set"): "chicken-khaja-set.jpg",
    ("Khaja Set", "Mutton Khaja set"): "mutton-khaja-set.jpg",
    ("Local Chicken", "Local Chicken Bhutuwa"): "local-chicken-bhutuwa.jpg",
    ("Mutton", "Mutton Bhutan"): "mutton-bhutan.jpg",
    ("Mutton", "Mutton Sadheko"): "mutton-sadeko.png",
    ("Traditional Nepali Thali", "Local Fish Thali"): "local-fish-thali.jpg",
    ("Traditional Nepali Thali", "Mutton Thali"): "mutton-thali.jpg",
    ("Traditional Nepali Thali", "Veg. Thali"): "veg-thali.jpg",
    ("Nepali Thukpa", "Chicken Thukpa"): "chicken-thukpa.jpg",
    ("Nepali Thukpa", "Egg Thukpa"): "egg-thukpa.jpg",
    ("Nepali Thukpa", "Veg Thukpa"): "veg-thukpa.jpg",
    ("Non-Veg Snacks", "Chicken Chilly"): "chicken-chilly.jpg",
    ("Veg Momo", "Veg Momo Plater"): "veg-momo-platter.jpg",
    ("Veg Snacks", "French fried"): "french-fries.jpg",
}
_MENU_PHOTO_MAP_PATH = ROOT / "menu_photos.json"


def _load_menu_photo_map() -> dict[str, str]:
    """Slug → image filename map generated from the hotel's photo set.

    Guards against a fresh clone/fresh database seeding menu cards without the
    pictures the production install has collected.
    """
    try:
        data = json.loads(_MENU_PHOTO_MAP_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    raw = data.get("by_slug") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {str(slug): str(filename) for slug, filename in raw.items() if filename}


_MENU_PHOTOS_BY_SLUG = _load_menu_photo_map()
_MENU_PHOTO_BACKFILL_KEY = "menu_photo_assets_backfill_v2"


def _menu_item_photo(category: str, name: str, slug: str = "") -> str:
    filename = _MENU_PHOTOS_BY_SLUG.get(slug) if slug else None
    if not filename:
        filename = MENU_ITEM_PHOTOS.get((category, name))
    return f"/static/menu-photos/{filename}" if filename else ""


def _attach_menu_photos(db: Session) -> int:
    """Backfill photos once without replacing custom or removed images."""
    if db.get(HotelSetting, _MENU_PHOTO_BACKFILL_KEY) is not None:
        return 0
    updated = 0
    for item in db.scalars(select(MenuItem)).all():
        if item.image:
            continue
        photo = _menu_item_photo(item.category, item.name, item.slug or "")
        if photo:
            item.image = photo
            updated += 1
    db.add(HotelSetting(key=_MENU_PHOTO_BACKFILL_KEY, value="done"))
    return updated


def _slugify(value: str) -> str:
    value = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()
    return value or "item"


def _validate_image_ref(value: str) -> str:
    """Menu images must be a local /static/ path or an http(s) URL."""
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("/static/"):
        return value
    if value.startswith(("http://", "https://")):
        return value
    raise ValueError("Image must be a /static/ path or an http(s) URL.")


class MenuItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    slug: str = Field(default="", max_length=180)
    category: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=2000)
    price: Decimal = Field(default=Decimal("0"), ge=0)
    image: str = Field(default="", max_length=300)
    available: bool = True

    @field_validator("image")
    @classmethod
    def _check_image(cls, value: str) -> str:
        return _validate_image_ref(value)

    @field_validator("name", "category")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("This field is required.")
        return value


class MenuItemMove(BaseModel):
    direction: Literal["up", "down"]


def require_admin(request: Request, db: Session = Depends(get_db)) -> User:
    """Admin-only guard for the menu write API.

    Swap this dependency for the real auth layer in production. It validates
    the session, the admin role and the CSRF token (``X-CSRF-Token`` header)
    on every state-changing request.
    """
    try:
        user = auth.current_user(request, db)
    except HTTPException as exc:
        if exc.status_code in (301, 302, 303, 307, 308):
            raise HTTPException(401, "Sign in to continue.") from exc
        raise
    if user.must_change_password:
        raise HTTPException(403, "Set a new password in the web app before continuing.")
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can manage the menu.")
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        check_csrf(request, request.headers.get("X-CSRF-Token"))
    return user


def _serialize_menu_item(item: MenuItem) -> dict:
    return {
        "id": item.id,
        "name": item.name,
        "slug": item.slug,
        "category": item.category,
        "description": item.description or "",
        "price": float(item.price or 0),
        "image": item.image or "",
        "available": bool(item.available),
        "order": item.sort_order,
    }


def _menu_items_sorted(db: Session) -> list[MenuItem]:
    return db.scalars(
        select(MenuItem).order_by(
            MenuItem.category.asc(), MenuItem.sort_order.asc(), MenuItem.id.asc()
        )
    ).all()


def _serialize_menu_items(db: Session) -> list[dict]:
    items = _menu_items_sorted(db)
    counts: dict[str, int] = {}
    for item in items:
        counts[item.category] = counts.get(item.category, 0) + 1
    rows = []
    for item in items:
        row = _serialize_menu_item(item)
        row["count"] = counts[item.category]
        rows.append(row)
    return rows


def _ensure_unique_slug(db: Session, base: str, exclude_id: int | None = None) -> str:
    slug = _slugify(base)
    candidate = slug
    n = 2
    while True:
        statement = select(MenuItem.id).where(MenuItem.slug == candidate)
        if exclude_id is not None:
            statement = statement.where(MenuItem.id != exclude_id)
        if db.scalar(statement) is None:
            return candidate
        candidate = f"{slug}-{n}"
        n += 1


def _next_category_order(db: Session, category: str) -> int:
    highest = db.scalar(
        select(func.max(MenuItem.sort_order)).where(MenuItem.category == category)
    )
    return (highest or 0) + 1


def _resequence_category(db: Session, category: str) -> None:
    items = db.scalars(
        select(MenuItem).where(MenuItem.category == category).order_by(
            MenuItem.sort_order.asc(), MenuItem.id.asc()
        )
    ).all()
    for index, item in enumerate(items, start=1):
        item.sort_order = index


def _seed_menu_cards() -> None:
    """Populate or sync the menu board from the canonical seeded menu list.

    Existing installs may already have menu cards; refresh them from the current
    source of truth (names/categories/prices/order/notes/photos) so a new clone
    or reseed matches the repository state without deleting custom-added items.
    """
    Base.metadata.create_all(bind=engine)
    with SessionLocal.begin() as db:
        existing_items = db.scalars(select(MenuItem)).all()
        by_slug = {item.slug: item for item in existing_items}
        by_name: dict[tuple[str, str], list[MenuItem]] = {}
        for item in existing_items:
            by_name.setdefault((item.category, item.name), []).append(item)
            by_name.setdefault(("", item.name), []).append(item)

        per_category: dict[str, int] = {}
        seen_slugs: set[str] = set()
        used_items: set[int] = set()

        def _available(candidate_item: MenuItem | None) -> MenuItem | None:
            if candidate_item is None or id(candidate_item) in used_items:
                return None
            return candidate_item

        def _first_available(items: list[MenuItem]) -> MenuItem | None:
            for candidate_item in items:
                if id(candidate_item) not in used_items:
                    return candidate_item
            return None

        for group, name, rate, _unit in MENU_ITEMS:
            order = per_category.get(group, 0) + 1
            per_category[group] = order
            slug = _slugify(name)
            candidate = slug
            suffix = 2
            while candidate in seen_slugs:
                candidate = f"{slug}-{suffix}"
                suffix += 1
            seen_slugs.add(candidate)

            item = _available(by_slug.get(candidate)) or _available(by_slug.get(slug))
            if item is None:
                item = (_first_available(by_name.get((group, name), []))
                        or _first_available(by_name.get(("", name), [])))
            if item is None:
                item = MenuItem(slug=candidate)
                db.add(item)
            used_items.add(id(item))
            item.name = name
            item.category = group
            item.description = MENU_NOTES.get((group, name), "")
            item.price = Decimal(str(rate))
            if not item.image:
                item.image = _menu_item_photo(group, name, candidate)
            item.available = True
            item.sort_order = order

        _attach_menu_photos(db)


@app.get("/api/menu-items", dependencies=[Depends(require_admin)])
def api_menu_items_list(db: Session = Depends(get_db)) -> JSONResponse:
    return JSONResponse({"items": _serialize_menu_items(db)})


@app.post("/api/menu-items", dependencies=[Depends(require_admin)])
def api_menu_items_create(payload: MenuItemIn, db: Session = Depends(get_db)) -> JSONResponse:
    category = payload.category.strip()
    item = MenuItem(
        name=payload.name.strip(),
        slug=_ensure_unique_slug(db, payload.slug or payload.name),
        category=category,
        description=payload.description.strip(),
        price=payload.price,
        image=payload.image.strip(),
        available=payload.available,
        sort_order=_next_category_order(db, category),
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return JSONResponse(
        {"item": _serialize_menu_item(item), "items": _serialize_menu_items(db)},
        status_code=201,
    )


@app.put("/api/menu-items/{item_id}", dependencies=[Depends(require_admin)])
def api_menu_items_update(item_id: int, payload: MenuItemIn, db: Session = Depends(get_db)) -> JSONResponse:
    item = db.get(MenuItem, item_id)
    if item is None:
        raise HTTPException(404, "Menu item not found.")
    old_category = item.category
    new_category = payload.category.strip()
    item.name = payload.name.strip()
    item.slug = _ensure_unique_slug(db, payload.slug or payload.name, exclude_id=item.id)
    item.category = new_category
    item.description = payload.description.strip()
    item.price = payload.price
    item.image = payload.image.strip()
    item.available = payload.available
    if new_category != old_category:
        item.sort_order = _next_category_order(db, new_category)
        _resequence_category(db, old_category)
    db.commit()
    db.refresh(item)
    return JSONResponse({"item": _serialize_menu_item(item), "items": _serialize_menu_items(db)})


@app.delete("/api/menu-items/{item_id}", dependencies=[Depends(require_admin)])
def api_menu_items_delete(item_id: int, db: Session = Depends(get_db)) -> JSONResponse:
    item = db.get(MenuItem, item_id)
    if item is None:
        raise HTTPException(404, "Menu item not found.")
    category = item.category
    db.delete(item)
    _resequence_category(db, category)
    db.commit()
    return JSONResponse({"ok": True, "items": _serialize_menu_items(db)})


@app.post("/api/menu-items/{item_id}/move", dependencies=[Depends(require_admin)])
def api_menu_items_move(item_id: int, payload: MenuItemMove, db: Session = Depends(get_db)) -> JSONResponse:
    item = db.get(MenuItem, item_id)
    if item is None:
        raise HTTPException(404, "Menu item not found.")
    siblings = db.scalars(
        select(MenuItem).where(MenuItem.category == item.category).order_by(
            MenuItem.sort_order.asc(), MenuItem.id.asc()
        )
    ).all()
    index = next((i for i, sibling in enumerate(siblings) if sibling.id == item.id), None)
    if index is None:
        raise HTTPException(404, "Menu item not found in its category.")
    swap_with = index - 1 if payload.direction == "up" else index + 1
    if 0 <= swap_with < len(siblings):
        other = siblings[swap_with]
        item.sort_order, other.sort_order = other.sort_order, item.sort_order
        _resequence_category(db, item.category)
        db.commit()
    return JSONResponse({"ok": True, "items": _serialize_menu_items(db)})


@app.post("/api/uploads/menu-image")
def upload_menu_image(request: Request, file: UploadFile = File(...), db: Session = Depends(get_db)) -> JSONResponse:
    require_admin(request, db)
    data = file.file.read(_MENU_MAX_UPLOAD_BYTES + 1)
    if len(data) > _MENU_MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Image is larger than 5 MB.")
    if len(data) < 12:
        raise HTTPException(422, "That file is not a usable image.")
    extension = None
    if data.startswith(b"\xff\xd8\xff"):
        extension = "jpg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        extension = "png"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        extension = "webp"
    if extension is None:
        raise HTTPException(422, "Only JPG, PNG or WebP images are accepted.")
    _MENU_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{secrets.token_hex(16)}.{extension}"
    (_MENU_IMAGE_DIR / filename).write_bytes(data)
    return JSONResponse({"url": f"/static/uploads/menu/{filename}"}, status_code=201)


def _menu_board_context(db: Session, is_admin: bool) -> dict:
    items = _serialize_menu_items(db)
    categories: list[str] = []
    for item in items:
        if item["category"] not in categories:
            categories.append(item["category"])
    return {
        "menu_items": items,
        "menu_item_count": len(items),
        "menu_categories": categories,
        "hotel_settings": _billing_settings(db),
        "is_admin": is_admin,
    }


@app.get("/menu", response_class=HTMLResponse)
def menu_page(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    return render(request, "menu.html", db, _menu_board_context(db, is_admin=False))


@app.get("/admin/menu", response_class=HTMLResponse)
def admin_menu_page(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    return render(request, "menu.html", db, _menu_board_context(db, is_admin=True))


@app.get("/catalog", response_class=HTMLResponse)
def catalog_page(
    request: Request, q: str = "", category: str = "all",
    status: str = "active", edit_id: int | None = None, saved: int = 0,
    db: Session = Depends(get_db),
):
    user_or_redirect(request, db)
    if category not in {"all", "restaurant", "food", "service", "room", "other"}:
        raise HTTPException(422, "Choose a valid catalog category.")
    if status not in {"active", "inactive", "all"}:
        raise HTTPException(422, "Choose a valid catalog status.")
    statement = select(CatalogItem)
    if status in {"active", "inactive"}:
        statement = statement.where(CatalogItem.active.is_(status == "active"))
    if category in {"restaurant", "food", "service", "room", "other"}:
        statement = statement.where(CatalogItem.category == category)
    if q.strip():
        term = f"%{q.strip()}%"
        statement = statement.where(
            or_(CatalogItem.name.ilike(term), CatalogItem.item_code.ilike(term))
        )
    items = db.scalars(
        statement.order_by(CatalogItem.category, CatalogItem.sort_order, CatalogItem.name)
        .limit(500)
    ).all()
    editing = db.get(CatalogItem, edit_id) if edit_id is not None else None
    if edit_id is not None and editing is None:
        raise HTTPException(404, "Catalog item not found.")
    return render(request, "catalog.html", db, {
        "items": items,
        "editing": editing,
        "q": q,
        "category_filter": category,
        "status_filter": status,
        "saved": saved == 1,
        "form_values": {},
    })


@app.post("/catalog/items")
async def catalog_item_save(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can edit the catalog.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    item_id = str(form.get("item_id", "")).strip()
    name = str(form.get("name", "")).strip()
    category = str(form.get("category", "")).strip()
    unit = str(form.get("unit", "")).strip() or "pcs"
    item_code = str(form.get("item_code", "")).strip()
    try:
        try:
            rate = Decimal(str(form.get("rate", "")))
            sort_order = int(str(form.get("sort_order", "0") or "0"))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Enter a valid price and sort order.") from exc
        if not name or len(name) > 160:
            raise ValueError("Item name is required and must be 160 characters or fewer.")
        if category not in {"restaurant", "food", "service", "room", "other"}:
            raise ValueError("Choose a valid item category.")
        if category == "room" and len(name) > 50:
            raise ValueError("Room type names must be 50 characters or fewer.")
        if not rate.is_finite() or rate < 0 or rate > Decimal("9999999999.99"):
            raise ValueError("Price must be a valid non-negative amount.")
        if not unit or len(unit) > 30 or len(item_code) > 80:
            raise ValueError("Unit must be 30 characters or fewer and item code 80 characters or fewer.")
        if sort_order < 0 or sort_order > 1_000_000:
            raise ValueError("Sort order must be between 0 and 1,000,000.")
        item = None
        if item_id:
            if not item_id.isdigit():
                raise ValueError("Select a valid catalog item.")
            item = db.get(CatalogItem, int(item_id))
            if item is None:
                raise HTTPException(404, "Catalog item not found.")
        else:
            item = CatalogItem(name=name, category=category)
            db.add(item)
        linked_rooms = []
        if item.id is not None and item.category == "room":
            linked_rooms = db.scalars(
                select(Room).where(Room.room_type_item_id == item.id)
            ).all()
            if linked_rooms and category != "room":
                raise ValueError("A room type assigned to rooms cannot be changed to another category.")
            if linked_rooms and len(name) > 50:
                raise ValueError("Room type names assigned to rooms must be 50 characters or fewer.")
        item.name = name
        item.category = category
        item.rate = rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        item.unit = unit
        item.item_code = item_code
        item.taxable = str(form.get("taxable", "")) in {"1", "on", "true"}
        item.sort_order = sort_order
        db.flush()
        for room in linked_rooms:
            room.type = item.name
            if not room.nightly_rate_override:
                room.nightly_rate = item.rate
        _audit(
            db, user, "catalog.save", "catalog_item", str(item.id),
            f"{item.name} · {item.category} · {item.rate:.2f}",
        )
        db.commit()
        return RedirectResponse(toast_url("/catalog?saved=1", "Catalog item saved.", "success"), status_code=303)
    except HTTPException:
        db.rollback()
        raise
    except (InvalidOperation, ValueError) as exc:
        db.rollback()
        items = db.scalars(
            select(CatalogItem).order_by(CatalogItem.category, CatalogItem.sort_order, CatalogItem.name)
            .limit(500)
        ).all()
        return render(request, "catalog.html", db, {
            "items": items, "editing": None, "q": "", "category_filter": "all",
            "status_filter": "all", "saved": False,
            "error": str(exc),
            "server_toast": toast_event(str(exc), "error"),
            "form_values": {
                "item_id": item_id, "name": name, "category": category,
                "rate": str(form.get("rate", "")), "unit": unit, "item_code": item_code,
                "taxable": str(form.get("taxable", "")) in {"1", "on", "true"},
                "sort_order": str(form.get("sort_order", "0")),
            },
        }, status_code=422)


@app.post("/catalog/items/{item_id}/active")
def catalog_item_set_active(
    request: Request, item_id: int, active: bool = Form(...),
    csrf_token: str = Form(""), db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can edit the catalog.")
    check_csrf(request, csrf_token)
    item = db.get(CatalogItem, item_id)
    if item is None:
        raise HTTPException(404, "Catalog item not found.")
    if item.category == "room" and not active and db.scalar(
        select(Room.id).where(Room.room_type_item_id == item.id, Room.active.is_(True))
    ) is not None:
        raise HTTPException(409, "A room type assigned to active rooms cannot be deactivated.")
    item.active = active
    _audit(db, user, "catalog.activate" if active else "catalog.deactivate",
           "catalog_item", str(item.id), item.name)
    db.commit()
    return RedirectResponse(toast_url("/catalog", "Catalog item reactivated." if active else "Catalog item deactivated.", "success" if active else "info"), status_code=303)


@app.get("/printer", response_class=HTMLResponse)
def printer_page(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can change printer settings.")
    return render(request, "printer.html", db, {
        "settings": _billing_settings(db),
        "saved": request.query_params.get("saved") == "1",
    })


@app.post("/printer")
async def printer_settings_save(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can change printer settings.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    keys = (
        "printer_paper_size", "printer_margins", "printer_show_logo",
        "printer_header", "printer_footer", "printer_contact_details",
        "printer_tax_details", "printer_copies", "printer_default_workflow",
        "printer_default_device",
    )
    values = {key: str(form.get(key, "")).strip() for key in keys}
    for key in (
        "printer_show_logo", "printer_header", "printer_footer",
        "printer_contact_details", "printer_tax_details",
    ):
        values[key] = "1" if str(form.get(key, "")).strip().lower() in {"1", "on", "true"} else "0"
    try:
        if values["printer_paper_size"] not in {"A4", "80", "58"}:
            raise ValueError("Choose A4, 80 mm, or 58 mm paper.")
        if values["printer_margins"] not in {"narrow", "normal", "wide"}:
            raise ValueError("Choose narrow, normal, or wide margins.")
        if values["printer_default_workflow"] not in {"preview", "direct"}:
            raise ValueError("Choose preview or direct print workflow.")
        if values["printer_copies"] not in {"1", "2", "3", "4", "5"}:
            raise ValueError("Copies must be between 1 and 5.")
        if len(values["printer_default_device"]) > 120:
            raise ValueError("Default printer name must be 120 characters or fewer.")
        for key in (
            "printer_show_logo", "printer_header", "printer_footer",
            "printer_contact_details", "printer_tax_details",
        ):
            if values[key] not in {"0", "1"}:
                raise ValueError("Printer display options must be enabled or disabled.")
        for key, value in values.items():
            db.merge(HotelSetting(key=key, value=value))
        _audit(db, user, "settings.printer.update", "printer", "configuration",
               "Printer layout and output settings updated")
        db.commit()
        return RedirectResponse(toast_url("/printer?saved=1", "Printer settings saved.", "success"), status_code=303)
    except ValueError as exc:
        db.rollback()
        values.update({key: str(form.get(key, "")) for key in keys})
        return render(request, "printer.html", db, {
            "settings": {**_billing_settings(db), **values},
            "error": str(exc),
            "saved": False,
        }, status_code=422)


@app.get("/printer/test", response_class=HTMLResponse)
def printer_test_page(request: Request, preview: bool = False, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can test printer settings.")
    settings = _billing_settings(db)
    guest = SimpleNamespace(
        name="Printer Test Guest", phone="9800000000", address="Khandbari",
        pan_vat_number="",
    )
    item = SimpleNamespace(
        description="Sample accommodation", quantity=Decimal("1"),
        rate=Decimal("2000.00"), discount_amount=Decimal("0.00"),
        vat_amount=Decimal("260.00"), amount=Decimal("2260.00"),
    )
    invoice = SimpleNamespace(
        id=0, invoice_number="PRINTER-TEST", issue_date=local_now(),
        invoice_type="Tax Invoice",
        language="Nepali" if settings.get("invoice_language") == "ne" else "English",
        bill_type="tax", guest_name=guest.name, guest_phone=guest.phone,
        guest_address=guest.address, guest_pan="", guest=guest, room_number="",
        room=None, payment_terms=settings.get("payment_terms", "Payment due on presentation."),
        items=[item], subtotal=Decimal("2000.00"), item_discount=Decimal("0.00"),
        discount_amount=Decimal("0.00"), net_subtotal=Decimal("2000.00"),
        service_charge_rate=Decimal("10.00"), service_charge=Decimal("200.00"),
        vat_rate=Decimal("13.00"), vat_amount=Decimal("260.00"),
        total=Decimal("2460.00"), paid_amount=Decimal("0.00"),
        balance=Decimal("2460.00"), copy_type=settings.get("invoice_copy", "Customer Copy"),
        payment_method="Cash", prepared_by="Printer setup", received_by="",
        notes="This is a sample only; it is not saved as a receipt.",
    )
    config = _printer_config(settings)
    return render(request, "print_invoice.html", db, {
        "invoice": invoice,
        "auto_print": not preview and config["workflow"] == "direct",
        "is_preview": preview,
        "hotel_settings": settings,
        "printer_config": config,
        "printer_logo_src": _printer_logo_source(settings),
        "is_test_print": True,
    })


@app.get("/staff", response_class=HTMLResponse)
def staff_page(
    request: Request, created: int = 0, saved: str = "", edit_id: int | None = None,
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Admin access required.")
    staff = db.scalars(select(User).order_by(User.role, User.full_name, User.username)).all()
    editing = db.get(User, edit_id) if edit_id is not None else None
    if edit_id is not None and editing is None:
        raise HTTPException(404, "Staff account not found.")
    return render(request, "staff.html", db, {
        "staff": staff,
        "created": created == 1,
        "saved": saved,
        "editing": editing,
        "form_values": {},
        "active_sessions_count": _active_sessions_by_user(db),
    })


def _active_sessions_by_user(db: Session) -> dict[str, int]:
    rows = db.execute(
        select(User.id, func.count(UserSession.id))
        .outerjoin(
            UserSession,
            (UserSession.user_id == User.id) & (UserSession.revoked_at.is_(None)),
        )
        .where(User.active.is_(True))
        .group_by(User.id)
    ).all()
    return {str(user_id): int(count) for user_id, count in rows}


def _staff_tracking_range(start: str, end: str) -> tuple[date, date, datetime, datetime]:
    today = local_now().date()
    try:
        start_date = date.fromisoformat(start.strip()) if start.strip() else today.replace(day=1)
        end_date = date.fromisoformat(end.strip()) if end.strip() else today
    except ValueError as exc:
        raise HTTPException(422, "Enter a valid tracking date range.") from exc
    if start_date > end_date:
        raise HTTPException(422, "The tracking start date must be on or before the end date.")
    start_dt = datetime.combine(start_date, time.min, BUSINESS_TZ).astimezone(timezone.utc).replace(tzinfo=None)
    end_dt = datetime.combine(end_date + timedelta(days=1), time.min, BUSINESS_TZ).astimezone(timezone.utc).replace(tzinfo=None)
    return start_date, end_date, start_dt, end_dt


def _staff_duration_label(seconds: int) -> str:
    minutes = max(0, int(seconds)) // 60
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def _staff_tracking_data(db: Session, start_dt: datetime, end_dt: datetime) -> dict:
    users = db.scalars(select(User).order_by(User.role, User.full_name, User.username)).all()
    buckets: dict[int, dict] = {}
    for person in users:
        buckets[person.id] = {
            "sessions": [], "stay_rows": [], "invoice_rows": [], "refunds": [],
            "deleted_drafts": [], "audit_rows": [], "guest_ids": set(),
            "sales": Decimal("0"), "discount": Decimal("0"), "collected": Decimal("0"),
            "void_count": 0, "void_amount": Decimal("0"), "error_count": 0,
            "error_amount": Decimal("0"), "session_seconds": 0,
            "active_sessions": 0, "last_signin": None, "error_rows": [],
        }

    for record in db.scalars(
        select(UserSession).where(
            UserSession.created_at >= start_dt, UserSession.created_at < end_dt
        ).order_by(UserSession.created_at.desc())
    ).all():
        bucket = buckets.get(record.user_id)
        if bucket is None:
            continue
        ended_at = record.revoked_at or record.last_seen_at or record.created_at
        seconds = max(0, int((ended_at - record.created_at).total_seconds()))
        bucket["sessions"].append({
            "session": record, "active": record.revoked_at is None,
            "ended_at": ended_at, "duration_label": _staff_duration_label(seconds),
        })
        bucket["session_seconds"] += seconds
        if record.revoked_at is None:
            bucket["active_sessions"] += 1
        if bucket["last_signin"] is None or record.created_at > bucket["last_signin"]:
            bucket["last_signin"] = record.created_at

    for stay in db.scalars(
        select(Stay).options(selectinload(Stay.guest), selectinload(Stay.room)).where(
            Stay.check_in >= start_dt, Stay.check_in < end_dt
        ).order_by(Stay.check_in.desc())
    ).all():
        bucket = buckets.get(stay.user_id)
        if bucket is None or _is_demo_guest(stay.guest):
            continue
        bucket["stay_rows"].append(stay)

    for invoice in db.scalars(
        select(Invoice).options(selectinload(Invoice.guest), selectinload(Invoice.room)).where(
            Invoice.issue_date >= start_dt, Invoice.issue_date < end_dt
        ).order_by(Invoice.issue_date.desc())
    ).all():
        if _is_demo_invoice(invoice):
            continue
        bucket = buckets.get(invoice.user_id)
        if bucket is None or invoice.status == "draft":
            continue
        bucket["invoice_rows"].append(invoice)
        if invoice.status in {"issued", "partial", "paid"}:
            bucket["sales"] += Decimal(str(invoice.total or 0))
            bucket["discount"] += (
                Decimal(str(invoice.discount_amount or 0))
                + Decimal(str(invoice.item_discount or 0))
            )
            if invoice.guest_id is not None:
                bucket["guest_ids"].add(invoice.guest_id)
        elif invoice.status == "void":
            bucket["void_count"] += 1
            bucket["void_amount"] += Decimal(str(invoice.total or 0))

    for payment in db.scalars(
        select(Payment).where(
            Payment.paid_at >= start_dt, Payment.paid_at < end_dt
        )
    ).all():
        bucket = buckets.get(payment.user_id)
        if bucket is not None:
            bucket["collected"] += Decimal(str(payment.amount or 0))

    for refund in db.scalars(
        select(Refund).where(
            Refund.refunded_at >= start_dt, Refund.refunded_at < end_dt
        ).order_by(Refund.refunded_at.desc())
    ).all():
        bucket = buckets.get(refund.user_id)
        if bucket is not None:
            bucket["refunds"].append(refund)

    draft_deletions = []
    for audit in db.scalars(
        select(AuditLog).where(
            AuditLog.created_at >= start_dt, AuditLog.created_at < end_dt
        ).order_by(AuditLog.created_at.desc())
    ).all():
        bucket = buckets.get(audit.user_id)
        if bucket is None:
            continue
        bucket["audit_rows"].append(audit)
        if audit.action == "invoice.delete_draft":
            draft_deletions.append(audit)

    draft_creators: dict[str, int] = {}
    draft_numbers = {audit.entity_id for audit in draft_deletions if audit.entity_id}
    if draft_numbers:
        rows = db.execute(
            select(AuditLog.entity_id, AuditLog.user_id, AuditLog.created_at).where(
                AuditLog.action == "invoice.draft",
                AuditLog.entity_id.in_(draft_numbers),
            ).order_by(AuditLog.created_at)
        ).all()
        for entity_id, creator_id, _created_at in rows:
            if creator_id is not None and entity_id not in draft_creators:
                draft_creators[entity_id] = creator_id
    for audit in draft_deletions:
        bucket = buckets.get(draft_creators.get(audit.entity_id, audit.user_id))
        if bucket is not None:
            bucket["deleted_drafts"].append(audit)

    totals = {
        "staff": len(users), "signins": 0, "active_sessions": 0,
        "checkins": 0, "customers": 0, "sales": Decimal("0"),
        "discount": Decimal("0"), "collected": Decimal("0"), "errors": 0,
        "error_amount": Decimal("0"), "session_seconds": 0,
    }
    for bucket in buckets.values():
        bucket["customers"] = len(bucket["guest_ids"])
        bucket["error_count"] = (
            bucket["void_count"] + len(bucket["deleted_drafts"]) + len(bucket["refunds"])
        )
        bucket["error_amount"] = bucket["void_amount"] + sum(
            (Decimal(str(refund.amount or 0)) for refund in bucket["refunds"]),
            Decimal("0"),
        )
        bucket["session_time"] = _staff_duration_label(bucket["session_seconds"])
        bucket["audit_rows"] = bucket["audit_rows"][:500]
        error_rows = []
        for invoice in bucket["invoice_rows"]:
            if invoice.status != "void":
                continue
            error_rows.append({
                "when": invoice.issue_date, "type": "Voided receipt",
                "reference": invoice.invoice_number,
                "amount": Decimal(str(invoice.total or 0)),
                "detail": invoice.guest_name or "",
                "href": f"/billing/invoices/{invoice.id}/invoice",
            })
        for audit in bucket["deleted_drafts"]:
            error_rows.append({
                "when": audit.created_at, "type": "Deleted draft",
                "reference": audit.entity_id or "Draft", "amount": None,
                "detail": audit.detail, "href": "",
            })
        for refund in bucket["refunds"]:
            error_rows.append({
                "when": refund.refunded_at,
                "type": "Refund" if refund.kind == "refund" else "Adjustment",
                "reference": refund.invoice_number,
                "amount": Decimal(str(refund.amount or 0)),
                "detail": f"{refund.method} · {refund.reason}".strip(" ·"),
                "href": f"/billing/invoices/{refund.invoice_id}/invoice" if refund.invoice_id else "",
            })
        error_rows.sort(key=lambda item: item["when"], reverse=True)
        bucket["error_rows"] = error_rows

        totals["signins"] += len(bucket["sessions"])
        totals["active_sessions"] += bucket["active_sessions"]
        totals["checkins"] += len(bucket["stay_rows"])
        totals["customers"] += bucket["customers"]
        totals["sales"] += bucket["sales"]
        totals["discount"] += bucket["discount"]
        totals["collected"] += bucket["collected"]
        totals["errors"] += bucket["error_count"]
        totals["error_amount"] += bucket["error_amount"]
        totals["session_seconds"] += bucket["session_seconds"]
    totals["session_time"] = _staff_duration_label(totals["session_seconds"])
    return {"users": users, "buckets": buckets, "totals": totals}


@app.get("/staff/tracking", response_class=HTMLResponse)
def staff_tracking_page(
    request: Request, start: str = "", end: str = "", db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Admin access required.")
    start_date, end_date, start_dt, end_dt = _staff_tracking_range(start, end)
    data = _staff_tracking_data(db, start_dt, end_dt)
    return render(request, "staff_tracking.html", db, {
        **data, "start": start_date.isoformat(), "end": end_date.isoformat(),
    })


@app.get("/staff/tracking/{staff_id}", response_class=HTMLResponse)
def staff_tracking_detail(
    request: Request, staff_id: int, start: str = "", end: str = "",
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Admin access required.")
    target = db.get(User, staff_id)
    if target is None:
        raise HTTPException(404, "Staff account not found.")
    start_date, end_date, start_dt, end_dt = _staff_tracking_range(start, end)
    data = _staff_tracking_data(db, start_dt, end_dt)
    return render(request, "staff_tracking_detail.html", db, {
        **data, "target": target, "bucket": data["buckets"][target.id],
        "start": start_date.isoformat(), "end": end_date.isoformat(),
    })


@app.get("/staff/sessions", response_class=HTMLResponse)
def staff_sessions_page(
    request: Request, user_id: int | None = None, db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Admin access required.")
    if user_id is None:
        users = db.scalars(
            select(User).where(User.active.is_(True)).order_by(User.role, User.full_name, User.username)
        ).all()
    else:
        target = db.get(User, user_id)
        if target is None or not target.active:
            raise HTTPException(404, "Staff account not found.")
        users = [target]
    sessions_by_user: dict[int, list[dict]] = {}
    for u in users:
        rows = db.execute(
            select(UserSession).where(
                UserSession.user_id == u.id,
            ).order_by(UserSession.last_seen_at.desc())
        ).scalars().all()
        sessions_by_user[u.id] = [
            {
                "id": row.id,
                "session_id": row.session_id,
                "ip_address": row.ip_address,
                "user_agent": row.user_agent,
                "created_at": row.created_at,
                "last_seen_at": row.last_seen_at,
                "revoked_at": row.revoked_at,
                "revoked_by": row.revoked_by,
                "revoked_reason": row.revoked_reason,
                "active": row.revoked_at is None,
            }
            for row in rows
        ]
    return render(request, "partials/staff_sessions.html", db, {
        "users": users,
        "sessions_by_user": sessions_by_user,
        "current_user_id": user.id,
    })


@app.post("/staff/sessions/{user_id:int}/{session_id}/revoke")
def revoke_staff_session(
    request: Request,
    user_id: int,
    session_id: str,
    csrf_token: str = Form(""),
    reason: str = Form(""),
    db: Session = Depends(get_db),
):
    actor = user_or_redirect(request, db)
    if actor.role != "admin":
        raise HTTPException(403, "Admin access required.")
    check_csrf(request, csrf_token)
    target = db.get(User, user_id)
    if target is None or not target.active:
        raise HTTPException(404, "Staff account not found.")
    session_record = db.scalar(
        select(UserSession).where(
            UserSession.id == session_id if session_id.isdigit()
            else UserSession.session_id == session_id,
            UserSession.user_id == user_id,
        )
    )
    if session_record is None:
        raise HTTPException(404, "Session not found.")
    if session_record.revoked_at is not None:
        raise HTTPException(409, "That session has already been revoked.")
    now = models.utcnow()
    session_record.revoked_at = now
    session_record.revoked_by_id = actor.id
    session_record.revoked_reason = reason.strip() or "Revoked by administrator"
    db.commit()
    _audit(
        db, actor, "session.revoke", "user", str(user_id),
        f"Revoked session for {target.username}: {session_record.session_id[:24]}... ({session_record.ip_address or 'unknown'}, {session_record.last_seen_at:%Y-%m-%d %H:%M}) — {session_record.revoked_reason}",
    )
    return RedirectResponse(
        toast_url(f"/staff/sessions?user_id={user_id}&revoked=1", "Session revoked.", "warning"),
        status_code=303,
    )


@app.post("/staff")
def create_staff_account(
    request: Request,
    username: str = Form(""),
    full_name: str = Form(""),
    password: str = Form(""),
    user_id: str = Form(""),
    role: str = Form("staff"),
    active: str | None = Form(None),
    active_present: str = Form(""),
    csrf_token: str = Form(...),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Admin access required.")
    check_csrf(request, csrf_token)

    username = username.strip().lower()
    full_name = full_name.strip()
    target = None
    if user_id.strip():
        try:
            target = db.get(User, int(user_id))
        except ValueError as exc:
            raise HTTPException(422, "Choose a valid staff account.") from exc
        if target is None:
            raise HTTPException(404, "Staff account not found.")
    is_active = (
        active == "on"
        if active is not None
        else target is None and active_present != "1"
    )
    form_values = {
        "username": username, "full_name": full_name, "role": role,
        "active": is_active,
    }
    error = None
    if len(username) < 3 or len(username) > 80:
        error = "Username must be between 3 and 80 characters."
    elif not username.isascii() or not all(char.isalnum() or char in "._-" for char in username):
        error = "Username may contain letters, numbers, dots, underscores, and hyphens."
    elif len(full_name) > 160:
        error = "Full name must be 160 characters or fewer."
    elif role not in {"admin", "staff"}:
        error = "Choose a valid staff role."
    elif target is None and len(password) < 8:
        error = "Password must be at least 8 characters."
    elif password and len(password) < 8:
        error = "Password must be at least 8 characters."
    elif len(password) > 256:
        error = "Password must be 256 characters or fewer."
    elif target is not None and target.id == user.id and (
        role != "admin" or not is_active
    ):
        error = "You cannot remove administrator access or disable your own account."
    elif target is not None and target.role == "admin" and target.active and (
        role != "admin" or not is_active
    ) and (db.scalar(select(func.count(User.id)).where(
        User.role == "admin", User.active.is_(True)
    )) or 0) <= 1:
        error = "At least one active administrator must remain."

    if error:
        staff = db.scalars(select(User).order_by(User.role, User.full_name, User.username)).all()
        return render(request, "staff.html", db, {
            "staff": staff, "error": error, "form_values": form_values,
            "editing": target, "created": False, "saved": "",
        }, status_code=422)

    if target is None:
        db.add(User(
            username=username,
            full_name=full_name or username,
            password_hash=auth.hash_password(password),
            role=role,
            active=is_active,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
        action = "staff.create"
        detail = f"Created {username} ({role})"
    else:
        credentials_changed = (
            password != ""
            or target.role != role
            or target.active != is_active
        )
        target.username = username
        target.full_name = full_name or username
        target.role = role
        target.active = is_active
        if password:
            target.password_hash = auth.hash_password(password)
            target.must_change_password = False
        if credentials_changed:
            target.session_version = (target.session_version or 0) + 1
        action = "staff.update"
        detail = f"Updated {username} ({role}, {'active' if target.active else 'disabled'})"
    try:
        _audit(db, user, action, "user", user_id.strip() or username, detail)
        db.commit()
        if target is not None and target is user:
            request.session["sv"] = user.session_version
    except IntegrityError:
        db.rollback()
        staff = db.scalars(select(User).order_by(User.role, User.full_name, User.username)).all()
        return render(request, "staff.html", db, {
            "staff": staff, "error": "That username is already in use.",
            "form_values": form_values, "editing": target,
            "created": False, "saved": "",
        }, status_code=409)
    return RedirectResponse(
        toast_url("/staff?created=1", "Staff account created.", "success")
        if target is None
        else toast_url("/staff?saved=updated", "Staff account updated.", "success"),
        status_code=303,
    )


@app.post("/staff/{staff_id}/delete")
def delete_staff_account(
    request: Request,
    staff_id: int,
    csrf_token: str = Form(...),
    db: Session = Depends(get_db),
):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Admin access required.")
    check_csrf(request, csrf_token)
    target = db.get(User, staff_id)
    if target is None:
        raise HTTPException(404, "Staff account not found.")
    if target.id == user.id:
        raise HTTPException(422, "You cannot delete the signed-in account.")
    if target.role == "admin" and target.active and (db.scalar(select(func.count(User.id)).where(
        User.role == "admin", User.active.is_(True), User.id != target.id
    )) or 0) == 0:
        raise HTTPException(422, "At least one active administrator must remain.")

    references = (
        (Invoice, Invoice.user_id),
        (Payment, Payment.user_id),
        (Refund, Refund.user_id),
        (Reservation, Reservation.user_id),
        (Stay, Stay.user_id),
        (RoomCharge, RoomCharge.user_id),
        (AuditLog, AuditLog.user_id),
    )
    if any(db.scalar(select(func.count()).select_from(model).where(column == target.id)) for model, column in references):
        raise HTTPException(
            409,
            "This account is linked to transaction or audit history. Disable it instead of deleting it.",
        )
    username = target.username
    db.delete(target)
    _audit(db, user, "staff.delete", "user", str(staff_id), f"Deleted {username}")
    db.commit()
    return RedirectResponse(toast_url("/staff?saved=deleted", "Staff account removed.", "warning"), status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can change hotel settings.")
    settings = _billing_settings(db)
    settings["payment_methods"] = ", ".join(_payment_methods(db))
    return render(request, "settings.html", db, {
        "settings": settings,
        "saved": request.query_params.get("saved") == "1",
    })


@app.post("/settings")
async def settings_save(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can change hotel settings.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    keys = (
        "hotel_name", "hotel_name_ne", "hotel_address1", "hotel_address2",
        "hotel_phone", "hotel_email", "hotel_website", "hotel_pan", "hotel_vat",
        "bill_prefix", "vat_rate", "service_charge_rate", "invoice_copy",
        "payment_terms", "payment_methods", "return_policy", "logo_path", "date_format",
        "invoice_language", "footer_note", "close_time",
    )
    values = {key: str(form.get(key, "")).strip() for key in keys}
    if "payment_methods" not in form:
        values["payment_methods"] = ", ".join(_payment_methods(db))
    if not values["close_time"]:
        values["close_time"] = _billing_settings(db).get("close_time", "00:05")
    try:
        if not values["hotel_name"] or len(values["hotel_name"]) > 160:
            raise ValueError("Hotel name is required and must be 160 characters or fewer.")
        limits = {
            "hotel_name_ne": 160, "hotel_address1": 240, "hotel_address2": 240,
            "hotel_phone": 40, "hotel_email": 180, "hotel_website": 180,
            "hotel_pan": 80, "hotel_vat": 80, "invoice_copy": 80,
            "payment_terms": 120, "return_policy": 1000, "logo_path": 500,
            "footer_note": 1000,
        }
        if any(len(values[key]) > limit for key, limit in limits.items()):
            raise ValueError("One or more settings exceed their allowed length.")
        values["payment_methods"] = _normalize_payment_methods(values["payment_methods"])
        if values["hotel_email"] and (
            "@" not in values["hotel_email"] or values["hotel_email"].startswith("@")
            or values["hotel_email"].endswith("@")
        ):
            raise ValueError("Enter a valid hotel email address.")
        logo_path = values["logo_path"]
        if logo_path and (
            not logo_path.startswith("/static/")
            or ".." in logo_path.split("/")
        ):
            raise ValueError("Logo path must be under /static/.")
        prefix = values["bill_prefix"].upper()
        if not prefix or len(prefix) > 12 or not prefix.isalnum():
            raise ValueError("Receipt prefix must contain only letters and digits (maximum 12).")
        values["bill_prefix"] = prefix
        try:
            vat = Decimal(values["vat_rate"])
            service = Decimal(values["service_charge_rate"])
        except InvalidOperation as exc:
            raise ValueError("VAT and service charge rates must be valid numbers.") from exc
        if (
            not vat.is_finite() or not service.is_finite()
            or not Decimal("0") <= vat <= Decimal("100")
            or not Decimal("0") <= service <= Decimal("100")
        ):
            raise ValueError("VAT and service charge must each be between 0 and 100.")
        values["vat_rate"] = format(vat.normalize(), "f")
        values["service_charge_rate"] = format(service.normalize(), "f")
        if values["date_format"] not in {"DD/MM/YYYY", "YYYY-MM-DD"}:
            raise ValueError("Date format must be DD/MM/YYYY or YYYY-MM-DD.")
        if values["invoice_language"] not in {"en", "ne"}:
            raise ValueError("Choose English or Nepali as the default receipt language.")
        try:
            close_time = time.fromisoformat(values["close_time"])
        except ValueError as exc:
            raise ValueError("Daily close time must be a valid 24-hour time.") from exc
        if close_time.second or close_time.microsecond:
            raise ValueError("Daily close time must use hours and minutes only.")
        values["close_time"] = close_time.strftime("%H:%M")
        for key, value in values.items():
            db.merge(HotelSetting(key=key, value=value))
        _audit(db, user, "settings.hotel.update", "hotel", "profile",
               "Hotel billing, receipt, and daily-close settings updated")
        db.commit()
        return RedirectResponse(toast_url("/settings?saved=1", "Hotel settings saved.", "success"), status_code=303)
    except ValueError as exc:
        db.rollback()
        values.update({
            key: str(form.get(key, values[key]))
            for key in keys
        })
        return render(request, "settings.html", db, {
            "settings": {**_billing_settings(db), **values},
            "error": str(exc),
            "saved": False,
        }, status_code=422)


# Website admin proxy
_WEBSITE_ADMIN_TOKEN = None
_WEBSITE_ADMIN_TOKEN_LOCK = threading.Lock()


async def _get_website_admin_token():
    global _WEBSITE_ADMIN_TOKEN
    with _WEBSITE_ADMIN_TOKEN_LOCK:
        if _WEBSITE_ADMIN_TOKEN:
            return _WEBSITE_ADMIN_TOKEN
        email = os.getenv("ARATI_WEBSITE_ADMIN_EMAIL", "aratiuser1@gmail.com").strip()
        password = os.getenv("ARATI_WEBSITE_ADMIN_PASSWORD", "SecurePass$#20255#4@%9")
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post("https://aratihotel.com.np/api/login", json={"email": email, "password": password})
                if resp.status_code == 200:
                    data = resp.json()
                    _WEBSITE_ADMIN_TOKEN = data.get("token")
                    return _WEBSITE_ADMIN_TOKEN
        except Exception:
            _log.exception("Failed to login to website admin")
        return None


@app.get("/website-admin", response_class=HTMLResponse)
def website_admin(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    user = db.get(User, request.session.get("user_id"))
    if not user or user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required.")
    return RedirectResponse(url="/website-admin/enquiries", status_code=303)


@app.get("/website-admin/enquiries", response_class=HTMLResponse)
def website_admin_enquiries(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    user = db.get(User, request.session.get("user_id"))
    if not user or user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required.")
    return render(request, "website_admin.html", db)


@app.api_route("/website-admin-proxy/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
@app.api_route("/website-admin-proxy", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def website_admin_proxy(request: Request, path: str = "", db: Session = Depends(get_db)):
    if request.method == "OPTIONS":
        return Response(status_code=200)
    user_or_redirect(request, db)
    user = db.get(User, request.session.get("user_id"))
    if not user or user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required.")
    
    token = await _get_website_admin_token()
    if not token:
        raise HTTPException(status_code=502, detail="Failed to authenticate with website admin")
    
    # Build target URL
    if not path:
        target_url = "https://aratihotel.com.np/admin-dashboard"
    elif path.startswith("http"):
        target_url = path
    else:
        target_url = f"https://aratihotel.com.np/{path}"
    if request.url.query:
        target_url += "?" + request.url.query
    
    headers = {}
    for k, v in request.headers.items():
        if k.lower() in ('host', 'content-length', 'connection', 'accept-encoding'):
            continue
        headers[k] = v
    headers['Authorization'] = f'Bearer {token}'
    headers['Host'] = 'aratihotel.com.np'
    
    body = await request.body()
    
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=False) as client:
        try:
            resp = await client.request(
                method=request.method,
                url=target_url,
                headers=headers,
                content=body,
            )
            response_headers = {}
            for k, v in resp.headers.items():
                kl = k.lower()
                if kl in ('content-encoding', 'content-length', 'transfer-encoding', 'connection'):
                    continue
                if kl in ('x-frame-options'):
                    continue
                if kl == 'location':
                    # Rewrite redirects to go through proxy if they go to aratihotel.com.np
                    loc = v
                    if loc.startswith('https://aratihotel.com.np/'):
                        loc = '/website-admin-proxy/' + loc.replace('https://aratihotel.com.np/', '')
                    elif loc.startswith('/'):
                        loc = '/website-admin-proxy' + loc
                    response_headers[k] = loc
                    continue
                response_headers[k] = v
            return Response(content=resp.content, status_code=resp.status_code, headers=response_headers, media_type=resp.headers.get('content-type'))
        except Exception:
            _log.exception("Proxy error")
            raise HTTPException(status_code=502, detail="Proxy error")


@app.get("/healthz")
@app.get("/health", include_in_schema=False)
@app.get("/api/health", include_in_schema=False)
def healthz(db: Session = Depends(get_db)):
    """Report application and database readiness, not just process liveness."""
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        _log.exception("Database health check failed")
        raise HTTPException(503, "Database is unavailable.") from exc
    return {"status": "ok", "database": "ok"}


# ---------------------------------------------------------------------------
# Income & Expenses — additive Finance module. Revenue is derived only from
# issued invoice lines; collections, refunds and expenses stay separate.
# ---------------------------------------------------------------------------
def _xpense_can_write(db: Session, user: User) -> bool:
    if user.role == "admin":
        return True
    row = db.get(HotelSetting, "expenses_staff_write")
    return bool(row and row.value == "1")


def _xpense_download(content: bytes, filename: str, media_type: str) -> Response:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", filename).strip("-.")
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{safe}"'},
    )


def _income_expenses_redirect(business_date: str, message: str, kind: str = "success") -> RedirectResponse:
    return RedirectResponse(
        toast_url(f"/income-expenses?date={business_date}", message, kind), status_code=303
    )


@app.get("/income-expenses")
def income_expenses_page(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    fallback = local_now().date().isoformat()
    try:
        business_date = income_service.parse_day(request.query_params.get("date"), fallback)
    except ValueError:
        business_date = fallback
    selected_date = date.fromisoformat(business_date)
    previous_day = (selected_date - timedelta(days=1)).isoformat()
    next_day = (selected_date + timedelta(days=1)).isoformat()
    try:
        month = income_service.parse_month(
            request.query_params.get("month"), business_date[:7]
        )
    except ValueError:
        month = business_date[:7]
    view = (request.query_params.get("view") or "daily").strip().lower()
    if view not in {"daily", "monthly", "yearly", "compare"}:
        view = "daily"

    accounting_service.ensure_day(db, business_date)
    db.commit()
    report = accounting_service.build_daily_report(db, business_date)
    monthly = accounting_service.monthly_summary(db, month)

    compare_date = ""
    compare_report = None
    if view == "compare":
        try:
            compare_date = income_service.parse_day(request.query_params.get("compare"))
            compare_report = accounting_service.build_daily_report(db, compare_date)
        except ValueError:
            compare_date = ""
            view = "daily"

    year = business_date[:4]
    year_income = income_service.build_income(db, f"{year}-01-01", f"{year}-12-31")
    year_expenses, _ = accounting_service.expense_rows(db, f"{year}-01-01", f"{year}-12-31")
    year_manual_income, _ = accounting_service.manual_income_rows(db, f"{year}-01-01", f"{year}-12-31")
    year_sheet = accounting_service.grocery_sheet_totals_by_date(db, f"{year}-01-01", f"{year}-12-31")
    year_by_month: dict[str, dict] = {}
    for key, values in year_income["by_date"].items():
        bucket = year_by_month.setdefault(key[:7], {
            "gross_income": 0.0, "discounts": 0.0, "refunds": 0.0,
            "net_income": 0.0, "collected": 0.0, "expenses": 0.0,
            "profit_loss": 0.0,
        })
        for field in ("gross_income", "discounts", "refunds", "net_income", "collected"):
            bucket[field] = round(bucket[field] + values.get(field, 0.0), 2)
        bucket["profit_loss"] = round(bucket["profit_loss"] + values.get("net_income", 0.0), 2)
    for row in year_manual_income:
        bucket = year_by_month.setdefault(row["business_date"][:7], {
            "gross_income": 0.0, "discounts": 0.0, "refunds": 0.0,
            "net_income": 0.0, "collected": 0.0, "expenses": 0.0,
            "profit_loss": 0.0,
        })
        bucket["gross_income"] = round(bucket["gross_income"] + row["amount"], 2)
        bucket["net_income"] = round(bucket["net_income"] + row["amount"], 2)
        bucket["profit_loss"] = round(bucket["profit_loss"] + row["amount"], 2)
    for row in year_expenses:
        bucket = year_by_month.setdefault(row["business_date"][:7], {
            "gross_income": 0.0, "discounts": 0.0, "refunds": 0.0,
            "net_income": 0.0, "collected": 0.0, "expenses": 0.0,
            "profit_loss": 0.0,
        })
        bucket["expenses"] = round(bucket["expenses"] + row["amount"], 2)
        bucket["profit_loss"] = round(bucket["profit_loss"] - row["amount"], 2)
    for key, values in year_sheet.items():
        bucket = year_by_month.setdefault(key[:7], {
            "gross_income": 0.0, "discounts": 0.0, "refunds": 0.0,
            "net_income": 0.0, "collected": 0.0, "expenses": 0.0,
            "profit_loss": 0.0,
        })
        sheet_total = round(values["grocery"] + values["salary"], 2)
        bucket["expenses"] = round(bucket["expenses"] + sheet_total, 2)
        bucket["profit_loss"] = round(bucket["profit_loss"] - sheet_total, 2)

    income_labels = {
        "Room Revenue": "Room Revenue",
        "Fooding": "Food Revenue",
        "Drinks": "Drinks Revenue",
    }
    income_table_rows = [
        {
            "description": income_labels.get(name, name),
            "amount": income_service.num(report["income"]["by_category"].get(name, 0.0)),
            "remarks": "Allocated from posted payments",
        }
        for name in income_service.INCOME_CATEGORIES
        if name != "Final / Grand Total"
    ]
    income_table_rows.extend(
        {
            "id": row["id"],
            "description": row["description"],
            "amount": row["amount"],
            "remarks": row["remarks"],
            "manual": True,
        }
        for row in report.get("manual_income", [])
    )

    snapshot_rows = []
    for snapshot in db.scalars(
        select(models.AccountingSnapshot)
        .where(models.AccountingSnapshot.business_date == business_date)
        .order_by(models.AccountingSnapshot.created_at.desc())
        .limit(10)
    ):
        try:
            totals = json.loads(snapshot.totals_json or "{}")
        except (TypeError, ValueError):
            totals = {}
        snapshot_rows.append({
            "version": snapshot.version,
            "kind": snapshot.kind,
            "created_by": snapshot.created_by,
            "created_at": snapshot.created_at,
            "net_income": float(totals.get("net_income") or 0),
            "expenses": float(totals.get("expenses") or 0),
            "profit_loss": float(totals.get("profit_loss") or 0),
        })

    payment_methods_setting = db.get(HotelSetting, "payment_methods")
    return render(request, "income_expenses.html", db, {
        "active_page": "income-expenses",
        "header_title": "Income & Expenses",
        "business_date": business_date,
        "previous_day": previous_day,
        "next_day": next_day,
        "report": report,
        "month": month,
        "monthly": monthly,
        "grocery_rows": report.get("grocery_rows", []),
        "salary_rows": report.get("salary_rows", []),
        "view": view,
        "compare_date": compare_date,
        "compare_report": compare_report,
        "year": year,
        "year_by_month": dict(sorted(year_by_month.items())),
        "categories": accounting_service.category_map(db),
        "snapshots": snapshot_rows,
        "can_write": _xpense_can_write(db, user),
        "is_admin": user.role == "admin",
        "income_categories": income_service.INCOME_CATEGORIES,
        "income_table_rows": income_table_rows,
        "payment_methods": tuple(
            part.strip() for part in (
                (payment_methods_setting.value if payment_methods_setting else "")
            ).split(",") if part.strip()
        ) or income_service.PAYMENT_METHODS,
    })


@app.post("/income-expenses/expenses/save")
async def income_expenses_save(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if not _xpense_can_write(db, user):
        raise HTTPException(403, "Your role cannot edit expenses.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    fallback_date = income_service.parse_day(
        str(form.get("business_date") or ""), local_now().date().isoformat()
    )
    try:
        expense_payload = json.loads(
            str(form.get("expense_rows_json") or form.get("rows_json") or "[]")
        )
        income_payload = json.loads(str(form.get("income_rows_json") or "[]"))
        if not isinstance(expense_payload, list) or not isinstance(income_payload, list):
            raise ValueError("Invalid ledger rows.")
        expense_changes = accounting_service.save_expense_rows(
            db, expense_payload, user, allow_closed=False
        )
        income_changes = accounting_service.save_manual_income_rows(
            db, income_payload, user, allow_closed=False
        )
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return _income_expenses_redirect(fallback_date, str(exc), "error")
    for change in expense_changes:
        accounting_service.audit(
            db, user, f"expense_{change['action']}", "expense",
            change["id"], json.dumps(change, sort_keys=True, default=str),
        )
    for change in income_changes:
        accounting_service.audit(
            db, user, f"manual_income_{change['action']}", "manual_income",
            change["id"], json.dumps(change, sort_keys=True, default=str),
        )
    db.commit()
    touched_days: set[str] = set()
    for change in [*expense_changes, *income_changes]:
        before_date = str(change.get("before", {}).get("business_date") or "")
        if before_date:
            touched_days.add(before_date)
    for item in [*expense_payload, *income_payload]:
        try:
            touched_days.add(income_service.parse_day(str(item.get("business_date") or "")))
        except ValueError:
            continue
    for business_date in touched_days:
        day = db.get(models.AccountingDay, business_date)
        if day and day.status == "closed":
            accounting_service.snapshot_correction(db, business_date, user.username)
    saved = len(expense_changes) + len(income_changes)
    target_date = sorted(touched_days)[-1] if touched_days else fallback_date
    return _income_expenses_redirect(target_date, f"Saved {saved} row(s).")


@app.post("/income-expenses/expenses/delete")
async def income_expenses_delete(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if not _xpense_can_write(db, user):
        raise HTTPException(403, "Your role cannot delete expenses.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    fallback_date = income_service.parse_day(
        str(form.get("business_date") or ""), local_now().date().isoformat()
    )
    try:
        expense_id = int(str(form.get("expense_id", "")))
        expense = db.get(models.Expense, expense_id)
        business_date = expense.business_date if expense else fallback_date
        change = accounting_service.delete_expense(
            db, expense_id, user, allow_closed=False
        )
    except (ValueError, TypeError) as exc:
        return _income_expenses_redirect(fallback_date, str(exc), "error")
    accounting_service.audit(
        db, user, "expense_delete", "expense", expense_id,
        json.dumps(change, sort_keys=True),
    )
    db.commit()
    day = db.get(models.AccountingDay, business_date)
    if day and day.status == "closed":
        accounting_service.snapshot_correction(db, business_date, user.username)
    return _income_expenses_redirect(business_date, "Expense deleted.", "warning")


@app.post("/income-expenses/income/delete")
async def income_expenses_income_delete(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if not _xpense_can_write(db, user):
        raise HTTPException(403, "Your role cannot delete income rows.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    fallback_date = income_service.parse_day(
        str(form.get("business_date") or ""), local_now().date().isoformat()
    )
    try:
        income_id = int(str(form.get("income_id", "")))
        income = db.get(models.ManualIncome, income_id)
        business_date = income.business_date if income else fallback_date
        change = accounting_service.delete_manual_income(
            db, income_id, user, allow_closed=False
        )
    except (ValueError, TypeError) as exc:
        return _income_expenses_redirect(fallback_date, str(exc), "error")
    accounting_service.audit(
        db, user, "manual_income_delete", "manual_income", income_id,
        json.dumps(change, sort_keys=True, default=str),
    )
    db.commit()
    day = db.get(models.AccountingDay, business_date)
    if day and day.status == "closed":
        accounting_service.snapshot_correction(db, business_date, user.username)
    return _income_expenses_redirect(business_date, "Income row deleted.", "warning")


@app.post("/income-expenses/categories")
async def income_expenses_categories(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can manage expense categories.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    action = str(form.get("action") or "add").strip()
    business_date = income_service.parse_day(
        str(form.get("business_date") or ""), local_now().date().isoformat()
    )
    target = f"/income-expenses?date={business_date}"
    try:
        if action == "add":
            name = str(form.get("name") or "").strip()
            if not name:
                raise ValueError("Category name is required.")
            existing = db.scalar(select(models.ExpenseCategory).where(
                func.lower(models.ExpenseCategory.name) == name.lower()
            ))
            if existing:
                return RedirectResponse(
                    toast_url(target, "That category already exists.", "warning"), status_code=303
                )
            category = accounting_service.get_or_create_category(db, name, user.username)
        else:
            category = db.get(models.ExpenseCategory, int(str(form.get("category_id", ""))))
            if category is None:
                raise ValueError("Category not found.")
            if action == "rename":
                new_name = str(form.get("name") or "").strip()
                if not new_name:
                    raise ValueError("New category name is required.")
                category.name = new_name[:100]
            elif action == "toggle":
                category.active = not category.active
            else:
                raise ValueError("Unknown category action.")
        accounting_service.audit(
            db, user, f"expense_category_{action}", "expense_category",
            category.id, json.dumps({"name": category.name, "active": category.active}),
        )
        db.commit()
        return RedirectResponse(
            toast_url(target, "Expense category saved.", "success"), status_code=303
        )
    except (ValueError, TypeError) as exc:
        return RedirectResponse(toast_url(target, str(exc), "error"), status_code=303)


@app.post("/income-expenses/close")
async def income_expenses_close(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can close an accounting day.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    business_date = income_service.parse_day(str(form.get("business_date") or ""))
    return_to = str(form.get("return_to") or "")
    if not return_to.startswith("/") or return_to.startswith("//"):
        return_to = ""
    created = accounting_service.close_day(db, business_date, user.username)
    accounting_service.audit(
        db, user, "accounting_day_close", "accounting_day", business_date,
        f"Snapshot created: {created}",
    )
    db.commit()
    return RedirectResponse(
        toast_url(
            return_to or f"/income-expenses?date={business_date}",
            f"{business_date} closed and snapshotted." if created else f"{business_date} was already closed.",
            "success" if created else "info",
        ),
        status_code=303,
    )


@app.post("/income-expenses/reopen")
async def income_expenses_reopen(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can reopen an accounting day.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    business_date = income_service.parse_day(str(form.get("business_date") or ""))
    reason = str(form.get("reason") or "")
    return_to = str(form.get("return_to") or "")
    if not return_to.startswith("/") or return_to.startswith("//"):
        return_to = ""
    try:
        accounting_service.reopen_day(db, business_date, user.username, reason)
    except ValueError as exc:
        return RedirectResponse(
            toast_url(return_to or "/income-expenses", str(exc), "error"), status_code=303
        )
    accounting_service.audit(
        db, user, "accounting_day_reopen", "accounting_day", business_date, reason
    )
    db.commit()
    return RedirectResponse(
        toast_url(
            return_to or f"/income-expenses?date={business_date}",
            f"{business_date} reopened for corrections.",
            "warning",
        ),
        status_code=303,
    )


def _groceries_redirect(business_date: str, message: str, kind: str = "success") -> RedirectResponse:
    return RedirectResponse(
        toast_url(f"/groceries?date={business_date}", message, kind), status_code=303
    )


@app.get("/groceries")
def groceries_page(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    fallback = local_now().date().isoformat()
    try:
        business_date = income_service.parse_day(request.query_params.get("date"), fallback)
    except ValueError:
        business_date = fallback
    selected_date = date.fromisoformat(business_date)
    previous_day = (selected_date - timedelta(days=1)).isoformat()
    next_day = (selected_date + timedelta(days=1)).isoformat()
    try:
        month = income_service.parse_month(request.query_params.get("month"), business_date[:7])
    except ValueError:
        month = business_date[:7]
    view = (request.query_params.get("view") or "daily").strip().lower()
    if view not in {"daily", "monthly", "yearly", "compare"}:
        view = "daily"

    accounting_service.ensure_day(db, business_date)
    db.commit()
    report = accounting_service.build_daily_report(db, business_date)
    grocery_rows, grocery_total = groceries_service.list_groceries(db, business_date)
    salary_rows, salary_total = groceries_service.list_salaries(db, business_date)
    bank_rows, bank_opening, bank_closing = groceries_service.list_bank(db, business_date)
    settings = _billing_settings(db)

    return render(request, "groceries.html", db, {
        "active_page": "groceries",
        "header_title": "Groceries",
        "business_date": business_date,
        "previous_day": previous_day,
        "next_day": next_day,
        "report": report,
        "month": month,
        "view": view,
        "grocery_rows": grocery_rows,
        "grocery_total": grocery_total,
        "salary_rows": salary_rows,
        "salary_total": salary_total,
        "bank_rows": bank_rows,
        "bank_opening": bank_opening,
        "bank_closing": bank_closing,
        "bank_opening_setting": income_service.num(
            float(settings.get("bank_opening_balance") or 0)
        ),
        "can_write": _xpense_can_write(db, user),
        "is_admin": user.role == "admin",
    })


@app.post("/groceries/save")
async def groceries_save(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if not _xpense_can_write(db, user):
        raise HTTPException(403, "Your role cannot edit this sheet.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    fallback_date = income_service.parse_day(
        str(form.get("business_date") or ""), local_now().date().isoformat()
    )
    try:
        payloads = {
            "grocery": json.loads(str(form.get("grocery_rows_json") or "[]")),
            "salary": json.loads(str(form.get("salary_rows_json") or "[]")),
            "bank": json.loads(str(form.get("bank_rows_json") or "[]")),
        }
        if any(not isinstance(rows, list) for rows in payloads.values()):
            raise ValueError("Invalid sheet rows.")
        allow_closed = False
        changes = {
            "grocery": groceries_service.save_simple_rows(
                db, models.GroceryEntry, payloads["grocery"], user,
                allow_closed=allow_closed, fallback_description="Grocery purchase",
            ),
            "salary": groceries_service.save_simple_rows(
                db, models.SalaryEntry, payloads["salary"], user,
                allow_closed=allow_closed, fallback_description="Salary payment",
            ),
            "bank": groceries_service.save_bank_rows(
                db, payloads["bank"], user, allow_closed=allow_closed,
            ),
        }
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return _groceries_redirect(fallback_date, str(exc), "error")

    touched_days: set[str] = set()
    for kind, rows in payloads.items():
        for change in changes[kind]:
            accounting_service.audit(
                db, user, f"{kind}_{change['action']}", kind,
                change["id"], json.dumps(change, sort_keys=True, default=str),
            )
            before_date = str(change.get("before", {}).get("business_date") or "")
            if before_date:
                touched_days.add(before_date)
        for item in rows:
            try:
                touched_days.add(income_service.parse_day(str(item.get("business_date") or "")))
            except ValueError:
                continue
    db.commit()
    for business_date in touched_days:
        day = db.get(models.AccountingDay, business_date)
        if day and day.status == "closed":
            accounting_service.snapshot_correction(db, business_date, user.username)
    saved = sum(len(rows) for rows in changes.values())
    return _groceries_redirect(fallback_date, f"Saved {saved} row(s).")


@app.post("/groceries/delete")
async def groceries_delete(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if not _xpense_can_write(db, user):
        raise HTTPException(403, "Your role cannot delete this sheet's rows.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    fallback_date = income_service.parse_day(
        str(form.get("business_date") or ""), local_now().date().isoformat()
    )
    kind = str(form.get("kind") or "").strip().lower()
    targets = {
        "grocery": (models.GroceryEntry, groceries_service.delete_simple_row),
        "salary": (models.SalaryEntry, groceries_service.delete_simple_row),
        "bank": (models.BankActivity, groceries_service.delete_bank_row),
    }
    if kind not in targets:
        return _groceries_redirect(fallback_date, "Unknown row type.", "error")
    try:
        row_id = int(str(form.get("row_id", "")))
        row = db.get(targets[kind][0], row_id)
        business_date = row.business_date if row else fallback_date
        allow_closed = False
        if kind == "bank":
            change = groceries_service.delete_bank_row(
                db, row_id, user, allow_closed=allow_closed
            )
        else:
            change = groceries_service.delete_simple_row(
                db, targets[kind][0], row_id, user, allow_closed=allow_closed
            )
    except (ValueError, TypeError) as exc:
        return _groceries_redirect(fallback_date, str(exc), "error")
    accounting_service.audit(
        db, user, f"{kind}_delete", kind, row_id,
        json.dumps(change, sort_keys=True, default=str),
    )
    db.commit()
    day = db.get(models.AccountingDay, business_date)
    if day and day.status == "closed":
        accounting_service.snapshot_correction(db, business_date, user.username)
    return _groceries_redirect(business_date, f"{kind.title()} row deleted.", "warning")


@app.get("/income-expenses/export.xlsx")
def income_expenses_export_xlsx(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    fallback = local_now().date().isoformat()
    business_date = income_service.parse_day(request.query_params.get("date"), fallback)
    month = income_service.parse_month(request.query_params.get("month"), business_date[:7])
    report = accounting_service.build_daily_report(db, business_date)
    workbook = accounting_export.build_workbook(
        report, monthly=accounting_service.monthly_summary(db, month)
    )
    buffer = io.BytesIO()
    workbook.save(buffer)
    return _xpense_download(
        buffer.getvalue(), f"income-expenses-{business_date}.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.get("/income-expenses/export.csv")
def income_expenses_export_csv(request: Request, db: Session = Depends(get_db)):
    user_or_redirect(request, db)
    business_date = income_service.parse_day(
        request.query_params.get("date"), local_now().date().isoformat()
    )
    report = accounting_service.build_daily_report(db, business_date)
    return _xpense_download(
        accounting_export.expenses_csv(report["expenses"]),
        f"expenses-{business_date}.csv", "text/csv; charset=utf-8",
    )


@app.get("/income-expenses/import-template.xlsx")
def income_expenses_import_template(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can import expenses.")
    buffer = io.BytesIO()
    accounting_export.template_workbook().save(buffer)
    return _xpense_download(
        buffer.getvalue(), "expense-import-template.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.get("/income-expenses/import")
def income_expenses_import_form(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can import expenses.")
    return render(request, "income_expenses_import.html", db, {
        "active_page": "income-expenses",
        "header_title": "Import Expenses",
        "business_date": local_now().date().isoformat(),
        "errors": [],
        "rows": [],
        "summary": None,
        "token": "",
        "is_admin": True,
    })


@app.post("/income-expenses/import/preview")
async def income_expenses_import_preview(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can import expenses.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    upload = form.get("file")
    if not isinstance(upload, StarletteUploadFile):
        return render(request, "income_expenses_import.html", db, {
            "active_page": "income-expenses", "header_title": "Import Expenses",
            "business_date": local_now().date().isoformat(),
            "errors": ["Choose an .xlsx or .csv file."], "rows": [], "summary": None,
            "token": "", "is_admin": True,
        }, status_code=400)
    content = await upload.read(2 * 1024 * 1024 + 1)
    if len(content) > 2 * 1024 * 1024:
        return render(request, "income_expenses_import.html", db, {
            "active_page": "income-expenses", "header_title": "Import Expenses",
            "business_date": local_now().date().isoformat(),
            "errors": ["The import file may not exceed 2 MB."], "rows": [], "summary": None,
            "token": "", "is_admin": True,
        }, status_code=400)
    rows, errors = accounting_service.parse_expense_upload(upload.filename or "", content)
    if not errors:
        errors = [] if rows else ["The file has no expense rows."]
    summary = accounting_service.validate_import_rows(db, rows) if rows else None
    token = ""
    if rows:
        token = secrets.token_urlsafe(24)
        batch = models.ExpenseImportBatch(
            token=token,
            filename=(upload.filename or "expenses")[:240],
            rows_json=json.dumps(rows, sort_keys=True, default=str),
            summary_json=json.dumps(summary or {}, sort_keys=True),
            status="preview",
            created_by=user.id,
            created_by_name=user.username,
        )
        db.add(batch)
        db.commit()
    return render(request, "income_expenses_import.html", db, {
        "active_page": "income-expenses",
        "header_title": "Import Expenses",
        "business_date": local_now().date().isoformat(),
        "errors": errors,
        "rows": rows,
        "summary": summary,
        "token": token,
        "is_admin": True,
    })


@app.post("/income-expenses/import/confirm")
async def income_expenses_import_confirm(request: Request, db: Session = Depends(get_db)):
    user = user_or_redirect(request, db)
    if user.role != "admin":
        raise HTTPException(403, "Only administrators can import expenses.")
    form = await request.form()
    check_csrf(request, str(form.get("csrf_token", "")))
    token = str(form.get("token") or "")
    allow_duplicates = str(form.get("allow_duplicates") or "").lower() in {"1", "on", "true"}
    try:
        summary = accounting_service.confirm_import(
            db, token, user, allow_duplicates=allow_duplicates
        )
    except ValueError as exc:
        return RedirectResponse(
            toast_url("/income-expenses/import", str(exc), "error"), status_code=303
        )
    accounting_service.audit(
        db, user, "expense_import_confirm", "expense_import", token,
        json.dumps(summary, sort_keys=True),
    )
    db.commit()
    return RedirectResponse(
        toast_url(
            "/income-expenses",
            f"Imported {summary.get('imported', 0)} expense(s); skipped {summary.get('skipped', 0)}.",
            "success",
        ),
        status_code=303,
    )
