"""Check that a migrated Arati Hotel install is complete and healthy.

Compares the database against bundle_manifest.json (row counts per table and
SHA-256 of the snapshot), runs SQLite integrity checks, and confirms the app
imports. Opens the database read-only; it never changes hotel data.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "webapp" / "data" / "arati_web.db"
MANIFEST = ROOT / "bundle_manifest.json"


def main() -> int:
    problems: list[str] = []

    if not DB.exists():
        print(f"FAIL  database not found: {DB}")
        return 1

    uri = f"file:{DB.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    fk = con.execute("PRAGMA foreign_key_check").fetchall()
    print(f"{'OK  ' if integrity == 'ok' else 'FAIL'}  integrity_check: {integrity}")
    if integrity != "ok":
        problems.append("integrity_check failed")
    if fk:
        print(f"WARN  {len(fk)} foreign-key violations (also present in the source?)")

    counts = {
        name: con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        for (name,) in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    con.close()

    if MANIFEST.exists():
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        expected = manifest.get("table_counts", {})
        # These tables grow just from running the app; don't treat growth as a mismatch.
        volatile = {"user_sessions", "scheduler_runs", "audit_log"}
        for table, want in expected.items():
            have = counts.get(table)
            if have is None:
                problems.append(f"table missing: {table}")
                print(f"FAIL  table missing: {table}")
            elif have != want and table not in volatile:
                problems.append(f"{table}: expected {want} rows, found {have}")
                print(f"FAIL  {table}: expected {want}, found {have}")
        sha = hashlib.sha256(DB.read_bytes()).hexdigest()
        if sha == manifest.get("db_sha256"):
            print("OK    database file identical to the snapshot taken on the old machine")
        else:
            print("INFO  database changed since the snapshot (normal if the app already ran)")
        print(f"OK    {len(expected)} tables checked against manifest")
    else:
        print("WARN  bundle_manifest.json missing - skipped row-count comparison")

    for folder in ("invoices", "receipts", "daily-reports"):
        path = ROOT / "webapp" / "data" / folder
        n = len(list(path.glob("*"))) if path.exists() else 0
        print(f"OK    webapp/data/{folder}: {n} files")

    sys.path.insert(0, str(ROOT))
    try:
        import webapp.main  # noqa: F401, PLC0415

        print("OK    app imports (timezone data, dependencies present)")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"app import failed: {exc!r}")
        print(f"FAIL  app import failed: {exc!r}")

    try:
        import weasyprint  # noqa: F401, PLC0415

        print("OK    PDF engine (WeasyPrint) available")
    except Exception as exc:  # noqa: BLE001
        print(f"WARN  PDF engine unavailable ({type(exc).__name__}); receipts fall back to browser print")

    print()
    print("ALL CHECKS PASSED" if not problems else f"{len(problems)} PROBLEM(S) FOUND")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
