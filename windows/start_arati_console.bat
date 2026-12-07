@echo off
REM Same as start_arati.bat but keeps a console open so errors are visible.
cd /d "%~dp0\.."
set PYTHONUTF8=1
if exist "C:\msys64\mingw64\bin\libpango-1.0-0.dll" set "WEASYPRINT_DLL_DIRECTORIES=C:\msys64\mingw64\bin"
".venv-web\Scripts\python.exe" arati_desktop.py
echo.
echo Arati Hotel exited. Log: %USERPROFILE%\.arati-hotel\desktop.log
pause
