@echo off
REM Interactive weekday launcher for VPS:
REM - skip NSE holidays
REM - single instance (lock file)
REM - upstox_token.py, main.py, then split_db_per_day.py (after exit)
REM Window stays open for monitoring after unlock/login.
setlocal EnableExtensions
cd /d "%~dp0"
if not exist "main.py" if exist "..\main.py" cd /d "%~dp0.."

set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe"
if not exist "%PY%" set "PY=python"

set "LOCK=%TEMP%\nifty_algo_weekday_open.lock"
REM Stale lock: if older than ~16h (from a prior day left open), delete it.
if exist "%LOCK%" (
  powershell -NoProfile -Command "if ((Get-Date) - (Get-Item -LiteralPath $env:LOCK).LastWriteTime -gt [TimeSpan]::FromHours(16)) { Remove-Item -LiteralPath $env:LOCK -Force; exit 0 } else { exit 1 }"
  if errorlevel 1 (
    echo Another NiftyAlgo launcher is already running.
    echo Close that CMD window or delete:
    echo   %LOCK%
    echo.
    timeout /t 30 >nul
    exit /b 0
  )
  echo Stale lock removed: %LOCK%
)
echo %DATE% %TIME% > "%LOCK%"

echo ===== %date% %time% =====
echo Working dir: %CD%
echo User: %USERNAME%  Session interactive — leave this window open to monitor.

"%PY%" -c "import sys; from core import ExpiryCalendar, today_ist; d=today_ist(); r=ExpiryCalendar.non_trading_reason(d); print(d, r); sys.exit(2 if r else 0)"
if errorlevel 2 (
  echo Not a trading day - skipping upstox_token.py and main.py
  del "%LOCK%" >nul 2>&1
  timeout /t 30 >nul
  exit /b 0
)
if errorlevel 1 (
  echo Holiday check failed — aborting
  goto :cleanup
)

echo.
echo [1/3] Refreshing Upstox access token...
"%PY%" upstox_token.py
if errorlevel 1 (
  echo upstox_token.py FAILED — not starting main.py
  goto :cleanup
)

echo.
echo [2/3] Starting main.py...
"%PY%" main.py
set "MAIN_EXIT=%ERRORLEVEL%"
echo.
echo main.py exited with code %MAIN_EXIT%

echo.
echo [3/3] Splitting per-day shards (read-only snapshot; live db not written)...
"%PY%" split_db_per_day.py
if errorlevel 1 (
  echo split_db_per_day.py FAILED — live db was not written; fix shards later
) else (
  echo split_db_per_day.py finished
)

:cleanup
del "%LOCK%" >nul 2>&1
echo.
echo Done. Press any key to close this window.
pause >nul
