#!/usr/bin/env python3
"""Build a zip that moves the whole Arati Hotel app (code + live data) to Windows.

* The SQLite database is copied with SQLite's online backup API from a
  READ-ONLY connection, so the live database is never modified and WAL
  contents are included. The copy is integrity-checked.
* Receipts, invoices, daily reports, photos and the .env file come along.
* Left out: virtualenv, git history, old backups, the 2.9 GB Flutter mobile app.

Usage:  python3 scripts/make_windows_bundle.py [--no-env] [--out DIR]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIVE_DB = ROOT / "webapp" / "data" / "arati_web.db"
TOP = "arati-hotel-billing"

INCLUDE_DIRS = ["webapp", "scripts", "windows", "tests", "docs"]
INCLUDE_FILES = ["arati_desktop.py", "README.md", "LICENSE", "arati_room_rate_card.pdf"]
SKIP_PARTS = {"__pycache__", ".pytest_cache", ".venv-web", ".git", "node_modules"}
SKIP_SUFFIX = {".pyc", ".db-wal", ".db-shm", ".log"}


def snapshot_database(dest: Path) -> dict[str, int]:
    """Consistent copy of the live DB; the source is opened read-only."""
    src = sqlite3.connect(f"file:{LIVE_DB.as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")  # single self-contained file
        dst.commit()
        result = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise SystemExit(f"Snapshot failed integrity_check: {result}")
        return {
            name: dst.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            for (name,) in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
    finally:
        src.close()
        dst.close()


def wanted(path: Path) -> bool:
    if any(part in SKIP_PARTS for part in path.parts):
        return False
    return path.suffix not in SKIP_SUFFIX and path.name != "arati_web.db"


def add_file(zf: zipfile.ZipFile, path: Path, arcname: str) -> None:
    if path.suffix == ".bat":  # cmd.exe is happiest with CRLF line endings
        text = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        zf.writestr(f"{TOP}/{arcname}", text)
    else:
        zf.write(path, f"{TOP}/{arcname}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--no-env", action="store_true", help="do not include .env (secrets)")
    parser.add_argument("--out", type=Path, default=ROOT / "dist", help="output directory")
    args = parser.parse_args()

    if not LIVE_DB.exists():
        raise SystemExit(f"Database not found: {LIVE_DB}")

    args.out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    bundle = args.out / f"arati-hotel-windows-{stamp}.zip"

    with tempfile.TemporaryDirectory() as tmp:
        snap = Path(tmp) / "arati_web.db"
        counts = snapshot_database(snap)
        sha = hashlib.sha256(snap.read_bytes()).hexdigest()
        manifest = {
            "created": datetime.now().isoformat(timespec="seconds"),
            "source_platform": sys.platform,
            "db_sha256": sha,
            "table_counts": counts,
        }

        n_files = 0
        with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for name in INCLUDE_DIRS:
                base = ROOT / name
                if not base.exists():
                    continue
                for path in sorted(base.rglob("*")):
                    if path.is_file() and wanted(path.relative_to(ROOT)):
                        add_file(zf, path, path.relative_to(ROOT).as_posix())
                        n_files += 1
            for name in INCLUDE_FILES:
                if (ROOT / name).exists():
                    add_file(zf, ROOT / name, name)
                    n_files += 1
            if not args.no_env and (ROOT / ".env").exists():
                zf.write(ROOT / ".env", f"{TOP}/.env")
                n_files += 1
            zf.write(snap, f"{TOP}/webapp/data/arati_web.db")
            zf.writestr(f"{TOP}/bundle_manifest.json", json.dumps(manifest, indent=2))

    size_mb = bundle.stat().st_size / 1_048_576
    print(f"Bundle: {bundle}  ({size_mb:.1f} MB, {n_files + 2} files)")
    print(f"Database snapshot verified OK: {len(counts)} tables, {sum(counts.values())} rows")
    if not args.no_env:
        print("NOTE: the zip contains your .env (passwords). Move it over USB/private link only.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
