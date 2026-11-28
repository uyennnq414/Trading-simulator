@echo off
rem Cai dat Trading Simulator tren Windows: tao .venv, cai thu vien, tao .env, giai nen 6 ngay demo, khoi tao DB.
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3.12 setup.py --initialize-database
) else (
  python setup.py --initialize-database
)
pause
