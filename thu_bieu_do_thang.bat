@echo off
rem Tai nen ngay SSI cho bieu do "1 thang (1D)". Can SSI_API_KEY va SSI_API_SECRET trong .env.
rem Cach dung: thu_bieu_do_thang.bat            (moc mac dinh 2026-11-17)
rem            thu_bieu_do_thang.bat 2026-11-27 (moc la ngay khac)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Chua cai dat. Chay install.bat truoc.
  exit /b 1
)
set "DATA_PROVIDER=SSI"
set "NGAY=%~1"
if "%NGAY%"=="" set "NGAY=2026-11-17"
echo Tai lich su SSI den phien %NGAY% va ghi file bo sung cho moi ngay mo phong...
".venv\Scripts\python.exe" collect.py history --date %NGAY% --overwrite
echo.
echo Xong. Khoi dong lai ung dung (stop.bat roi start.bat) de xem bieu do 1 thang.
pause
