@echo off
rem Mo Trading Simulator (Historical Replay). Vi du: start.bat --historical-at 2026-11-13T09:00:00+07:00 --confirm-switch
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Chua cai dat. Chay install.bat truoc.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" start.py %*
if %errorlevel%==0 start "" http://127.0.0.1:8501
