@echo off
rem One-shot Binance market monitor run.
rem Fetches current Binance data, ranks the top/bottom 24h movers,
rem and sends a report to the configured Telegram chat immediately.
rem Does not wait for the next UTC hour boundary.
cd /d "%~dp0.."
"C:\Program Files\Python311\python.exe" "H:\Rafli\kambek\main.py" --once
echo.
echo Exit code: %ERRORLEVEL%
pause
