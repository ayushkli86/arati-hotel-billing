@echo off
setlocal EnableExtensions
REM ============================================================
REM  Arati Hotel - one-time setup on Windows
REM  Run this once after unzipping the bundle (double-click it).
REM ============================================================
cd /d "%~dp0\.."
set "ROOT=%CD%"
set PYTHONUTF8=1

echo.
echo === Arati Hotel Windows setup ===
echo Folder: %ROOT%
echo.

REM ---- 1. Find Python -------------------------------------------------
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo Python 3 was not found.
  echo Installing Python 3.13 with winget...
  winget install -e --id Python.Python.3.13 --accept-source-agreements --accept-package-agreements
  echo.
  echo Python was installed. CLOSE this window and run setup_windows.bat again.
  pause
  exit /b 1
)
%PY% --version
if errorlevel 1 goto :fail

REM ---- 2. Virtual environment + dependencies -------------------------
if not exist ".venv-web\Scripts\python.exe" (
  echo Creating virtual environment...
  %PY% -m venv .venv-web
  if errorlevel 1 goto :fail
)
set "VPY=%ROOT%\.venv-web\Scripts\python.exe"
"%VPY%" -m pip install --upgrade pip
"%VPY%" -m pip install -r webapp\requirements.txt pytest
if errorlevel 1 goto :fail

REM ---- 3. PDF support (WeasyPrint needs the GTK/Pango runtime) -------
set "WEASYPRINT_DLL_DIRECTORIES="
if exist "C:\msys64\mingw64\bin\libpango-1.0-0.dll" set "WEASYPRINT_DLL_DIRECTORIES=C:\msys64\mingw64\bin"
"%VPY%" -c "import weasyprint" >nul 2>nul
if errorlevel 1 (
  echo.
  echo PDF export needs the Pango/GTK runtime ^(small, one-time install^).
  choice /M "Install it now using MSYS2 (recommended)"
  if not errorlevel 2 (
    winget install -e --id MSYS2.MSYS2 --accept-source-agreements --accept-package-agreements
    if exist "C:\msys64\usr\bin\bash.exe" (
      "C:\msys64\usr\bin\bash.exe" -lc "pacman -S --noconfirm mingw-w64-x86_64-pango"
      set "WEASYPRINT_DLL_DIRECTORIES=C:\msys64\mingw64\bin"
    ) else (
      echo MSYS2 not found at C:\msys64 - PDF export will fall back to browser print.
    )
  )
)

REM ---- 4. Verify data + app ------------------------------------------
echo.
echo Verifying database and app...
"%VPY%" windows\verify_install.py
if errorlevel 1 (
  echo.
  echo Verification reported problems - see messages above.
  pause
  exit /b 1
)

REM ---- 5. Desktop shortcut -------------------------------------------
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\Arati Hotel.lnk');" ^
  "$s.TargetPath='%ROOT%\windows\start_arati.bat';$s.WorkingDirectory='%ROOT%';$s.WindowStyle=7;$s.Save()"

echo.
echo ============================================================
echo  Setup complete. Use the "Arati Hotel" shortcut on your Desktop.
echo ============================================================
pause
exit /b 0

:fail
echo.
echo Setup failed. Scroll up for the error message.
pause
exit /b 1
