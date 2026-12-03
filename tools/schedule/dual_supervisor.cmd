@echo off
setlocal
set PYTHONUTF8=1
set PYTHONUNBUFFERED=1
cd /d "%~dp0..\.."
".venv\Scripts\pythonw.exe" "scripts\dual_supervisor.py" --mode live --profile small_account
exit /b %ERRORLEVEL%
