@echo off
REM ============================================================
REM   ONE-CLICK: starts the Web Dashboard AND the Telegram bot
REM   in two separate windows so they run side by side.
REM ============================================================
cd /d "%~dp0"

echo Launching Web Dashboard in a new window...
start "Trading Bot - Web Dashboard" cmd /k "START_HERE_WINDOWS.bat"

REM Give the dashboard a moment to set up the shared .venv first
timeout /t 5 /nobreak >nul

echo Launching Telegram Bot in a new window...
start "Trading Bot - Telegram" cmd /k "run.bat"

echo.
echo Both launchers were opened in their own windows.
echo Close each window individually to stop that component.
echo.
pause
