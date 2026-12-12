@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" bot.py %*
) else (
    py -3 bot.py %*
)
if errorlevel 1 pause
