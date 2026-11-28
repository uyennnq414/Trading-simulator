@echo off
rem Bo thu thap du lieu (tuy chon). Vi du: collect.bat status ^| collect.bat start --background ^| collect.bat stop
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Chua cai dat. Chay install.bat truoc.
  exit /b 1
)
".venv\Scripts\python.exe" collect.py %*
