@echo off
REM Starts Arati Hotel in its own app window (no console). Logs: %USERPROFILE%\.arati-hotel\desktop.log
cd /d "%~dp0\.."
set PYTHONUTF8=1
if exist "C:\msys64\mingw64\bin\libpango-1.0-0.dll" set "WEASYPRINT_DLL_DIRECTORIES=C:\msys64\mingw64\bin"
if not exist ".venv-web\Scripts\pythonw.exe" (
  echo Run windows\setup_windows.bat first.
  pause
  exit /b 1
)
start "" ".venv-web\Scripts\pythonw.exe" arati_desktop.py
