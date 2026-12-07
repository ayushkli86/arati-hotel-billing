#!/usr/bin/env python3
# Copyright 2026 AI Memory System. All rights reserved.
"""Clear transactional hotel data so the install starts fresh.

Rooms, catalog items, menu cards, users and hotel settings are kept. Every
booking, stay, invoice, KOT, order, payment, refund, guest, report and audit
row is deleted, children before parents, after a verified backup is written to
``backups/``.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "webapp" / "data" / "arati_web.db"
BACKUP_DIR = ROOT / "backups"

KEEP_TABLES = ("users", "rooms", "catalog_items", "menu_items", "hotel_settings")

DELETE_ORDER = (
    "future_payments",
    "refunds",
    "payments",
    "invoice_items",
    "kot_orders",
    "room_charges",
    "order_items",
    "orders",
    "kots",
    "invoices",
    "stays",
    "reservations",
    "guests",
    "daily_reports",
    "scheduler_runs",
    "audit_log",
    "user_sessions",
    "staff_attendance",
    "expenses",
    "grocery_entries",
    "salary_entries",
    "manual_incomes",
    "bank_activities",
    "accounting_snapshots",
    "accounting_days",
    "expense_import_batches",
)

assert not set(KEEP_TABLES) & set(DELETE_ORDER)


def _resolve_db(value: str | None) -> Path:
    raw = value or os.getenv("ARATI_WEB_DATABASE_URL", "").strip() or str(DEFAULT_DB)
    if raw.startswith("sqlite:///"):
        raw = raw.removeprefix("sqlite:///")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (ROOT / path).resolve()
    return path


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def _counts(conn: sqlite3.Connection, tables: tuple[str, ...] | list[str]) -> dict[str, int]:
    existing = _table_names(conn)
    result: dict[str, int] = {}
    for table in tables:
        if table in existing:
            result[table] = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    return result


def _backup(conn: sqlite3.Connection, db_path: Path) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = BACKUP_DIR / f"{db_path.stem}-before-clear-{stamp}.db"
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    destination = sqlite3.connect(target)
    try:
        conn.backup(destination)
    finally:
        destination.close()

    check = sqlite3.connect(target)
    try:
        integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"backup integrity check failed: {integrity}")
        source_counts = _counts(conn, sorted(_table_names(conn)))
        backup_counts = _counts(check, sorted(_table_names(check)))
        if source_counts != backup_counts:
            raise RuntimeError("backup row counts do not match the source database")
    finally:
        check.close()
    return target


def _print_counts(title: str, before: dict[str, int], after: dict[str, int]) -> None:
    print(title)
    print(f"  {'table':<20}{'before':>8}{'after':>8}")
    for table in sorted(before):
        print(f"  {table:<20}{before[table]:>8}{after.get(table, 0):>8}")


def clear_database(db_path: Path, *, dry_run: bool, vacuum: bool) -> int:
    if not db_path.is_file():
        print(f"database not found: {db_path}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        existing = _table_names(conn)
        kept = [t for t in KEEP_TABLES if t in existing]
        cleared = [t for t in DELETE_ORDER if t in existing]
        before = _counts(conn, kept + cleared)

        if dry_run:
            after = {**before, **{t: 0 for t in cleared}}
            _print_counts(f"Dry run for {db_path} (no changes written):", before, after)
            print("Kept tables: " + ", ".join(kept))
            return 0

        backup_path = _backup(conn, db_path)
        print(f"Backup written and verified: {backup_path}")

        with conn:
            if "daily_reports" in existing:
                conn.execute("UPDATE daily_reports SET superseded_by = NULL WHERE superseded_by IS NOT NULL")
            for table in cleared:
                conn.execute(f'DELETE FROM "{table}"')
            if "sqlite_sequence" in existing and cleared:
                placeholders = ",".join("?" for _ in cleared)
                conn.execute(
                    f"DELETE FROM sqlite_sequence WHERE name IN ({placeholders})",
                    cleared,
                )
            # Occupancy is read from rooms.status, not from stays; without this
            # the dashboard still shows the cleared stays as occupied rooms.
            if "rooms" in existing:
                conn.execute("UPDATE rooms SET status = 'available'")

        after = _counts(conn, kept + cleared)
        _print_counts(f"Cleared {db_path}:", before, after)

        changed = [t for t in kept if before.get(t) != after.get(t)]
        if changed:
            raise RuntimeError(
                "kept table row counts changed: " + ", ".join(changed)
                + f" (restore from {backup_path})"
            )
        remaining = {t: after.get(t, 0) for t in cleared if after.get(t, 0)}
        if remaining:
            raise RuntimeError(f"transactional rows remain: {remaining}")

        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(
                f"foreign key check failed ({len(violations)} rows); restore from {backup_path}"
            )

        if vacuum:
            conn.execute("VACUUM")
        print("Foreign key check: ok")
        print(f"Backup: {backup_path}")
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="path or sqlite:/// URL (default: ARATI_WEB_DATABASE_URL or webapp/data/arati_web.db)")
    parser.add_argument("--dry-run", action="store_true", help="show what would be deleted without writing")
    parser.add_argument("--yes", action="store_true", help="confirm deletion of transactional data")
    parser.add_argument("--vacuum", action="store_true", help="compact the database after clearing")
    args = parser.parse_args()

    if not args.dry_run and not args.yes:
        parser.error("refusing to delete data without --yes (use --dry-run to preview)")

    return clear_database(_resolve_db(args.db), dry_run=args.dry_run, vacuum=args.vacuum)


if __name__ == "__main__":
    raise SystemExit(main())
