@echo off
rem Tai nen ngay SSI cho bieu do "1 thang (1D)". Can SSI_API_KEY va SSI_API_SECRET trong .env.
rem Cach dung: thu_bieu_do_thang.bat             tai tu SSI toi phien 2026-11-17 roi dung file bieu do
rem            thu_bieu_do_thang.bat 2026-11-27  tai toi phien khac
rem            thu_bieu_do_thang.bat offline     khong goi SSI: dung lai file bieu do tu data\collector\SSI\ssi_lich_su.sqlite
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Chua cai dat. Chay install.bat truoc.
  exit /b 1
)
set "DATA_PROVIDER=SSI"
if /i "%~1"=="offline" (
  echo Dung lai file bieu do 1 thang tu kho lich su SSI da tai, khong goi API...
  ".venv\Scripts\python.exe" collect.py history --offline --overwrite
  goto done
)
set "NGAY=%~1"
if "%NGAY%"=="" set "NGAY=2026-11-17"
echo Tai lich su SSI den phien %NGAY% va ghi file bo sung cho moi ngay mo phong...
".venv\Scripts\python.exe" collect.py history --date %NGAY% --overwrite
:done
echo.
echo Xong. Khoi dong lai ung dung (stop.bat roi start.bat) de xem bieu do 1 thang.
pause
