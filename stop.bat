@echo off
rem Dung FastAPI va Streamlit cua Trading Simulator.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Chua cai dat. Chay install.bat truoc.
  exit /b 1
)
".venv\Scripts\python.exe" stop.py %*
