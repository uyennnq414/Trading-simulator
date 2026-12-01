@echo off
rem Chay bo kiem thu tu dong (pytest) cho cac ham tinh toan va du lieu demo.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Chua cai dat. Chay install.bat truoc.
  exit /b 1
)
".venv\Scripts\python.exe" -m pytest %*
