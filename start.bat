@echo off
rem 像素辦公室：開啟浮動（迷你）視窗。參數會轉給 app\float_office.py，例如 start.bat --corner tl
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1
where pythonw.exe >nul 2>nul
if not errorlevel 1 (
  start "" pythonw.exe "%~dp0app\float_office.py" %*
  exit /b 0
)
where py.exe >nul 2>nul
if not errorlevel 1 (
  start "" /min py.exe -3 "%~dp0app\float_office.py" %*
  exit /b 0
)
echo 找不到 Python。請先安裝 Python 3.11 以上：https://www.python.org/downloads/
pause
exit /b 1
