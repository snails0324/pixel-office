@echo off
chcp 65001 >nul
rem Pixel Office launcher. Double-click to open the floating office. Args are passed on, e.g. start.bat --corner tl
rem Keep this file ASCII before the chcp line and saved with CRLF line endings, or cmd misreads it.
cd /d "%~dp0" || exit /b 1

rem 1) Windows py launcher: picks the newest real Python install (not another app's virtualenv on PATH)
where pyw.exe >nul 2>nul
if not errorlevel 1 (
  py.exe -3 -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul
  if not errorlevel 1 (
    start "" pyw.exe -3 "%~dp0app\float_office.py" %*
    exit /b 0
  )
)

rem 2) pythonw on PATH
where pythonw.exe >nul 2>nul
if not errorlevel 1 (
  python.exe -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul
  if not errorlevel 1 (
    start "" pythonw.exe "%~dp0app\float_office.py" %*
    exit /b 0
  )
)

echo 找不到 Python 3.11 以上。請先安裝：https://www.python.org/downloads/
echo （安裝時勾選 Add python.exe to PATH）
pause
exit /b 1
