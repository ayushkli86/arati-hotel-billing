# Moving Arati Hotel to a Windows PC

## On the old (Linux) machine
Close the app, then:

    python3 scripts/make_windows_bundle.py

This writes `dist/arati-hotel-windows-<timestamp>.zip` containing the code, a verified
copy of the database (all tables), receipts / invoices / daily reports, photos and `.env`.
The live database is only read, never modified. Use `--no-env` to leave out `.env`.

Copy the zip to the Windows PC (USB drive or private link - it contains passwords).

## On the Windows PC
1. Unzip anywhere that is not under `Program Files` (e.g. `C:\Arati\`).
2. Double-click `windows\setup_windows.bat` (needs internet once). It installs Python if
   missing, creates the virtual environment, installs dependencies, offers to install the
   PDF runtime, verifies the database against the manifest, and creates a Desktop shortcut.
3. Open **Arati Hotel** from the Desktop. Same logins as before.

Troubleshooting: run `windows\start_arati_console.bat` to see errors, or read
`%USERPROFILE%\.arati-hotel\desktop.log`.

## Rules for the move
- Only ONE machine should be used for live billing at a time. After the move, stop using
  the Linux copy, otherwise the two databases will drift apart.
- To move again later, rebuild a fresh bundle; do not copy the `.db` file by hand
  (SQLite WAL mode keeps recent entries in side files).
- The Flutter mobile KOT app (`arati_kot_mobile`) is not part of the bundle.

## What was changed for Windows
- `arati_desktop.py`: file locking, browser detection (Chrome/Edge/Brave), error dialog and
  shortcut logic are now cross-platform; Linux behaviour is unchanged.
- `webapp/daily_closing.py`: WeasyPrint is imported only when a PDF is generated, so a
  missing PDF runtime can no longer stop the app from starting.
- `webapp/requirements.txt`: added `tzdata` on Windows (the app uses `Asia/Kathmandu`).
