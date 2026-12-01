@echo off
setlocal
cd /d "%~dp0.."

if "%~1"=="--analyzer-loop" goto :analyzer_loop

start "Binance Market Monitor" cmd /k "cd /d "%CD%" && python main.py"
start "Binance AI Analyzer" cmd /k ""%~f0" --analyzer-loop"
exit /b 0

:analyzer_loop
python -m analyzer
if errorlevel 78 (
    echo AI Analyzer halted with exit code %ERRORLEVEL%.
    pause
    exit /b %ERRORLEVEL%
)
if errorlevel 2 if not errorlevel 3 (
    echo AI Analyzer configuration error ^(exit code 2^).
    pause
    exit /b 2
)
timeout /t 5 /nobreak >nul
goto :analyzer_loop
