@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================
echo   PC Media Remote / 电脑媒体遥控器
echo ============================================
echo.

where python >nul 2>nul
if %errorlevel%==0 (
  set PY=python
) else (
  where py >nul 2>nul
  if %errorlevel%==0 (
    set PY=py
  ) else (
    echo [ERROR] Python not found. Please install Python 3.9+ from python.org
    pause
    exit /b 1
  )
)

echo Starting server with %PY% ...
echo Phone: open the address shown below on the SAME WiFi.
echo.
%PY% server.py
pause
