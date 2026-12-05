@echo off
setlocal
set PYTHONUTF8=1
set PYTHONUNBUFFERED=1
cd /d "%~dp0..\.."
".venv\Scripts\pythonw.exe" "scripts\zc_supervisor.py" --mode live --profile snowball
exit /b %ERRORLEVEL%
