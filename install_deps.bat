@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo Installing optional dependencies...
echo (volume slider: pycaw ^| now-playing + cover color: winrt modules)
echo.

where python >nul 2>nul
if %errorlevel%==0 (
  set PY=python
) else (
  set PY=py
)

%PY% -m pip install pycaw comtypes winrt-runtime winrt-Windows.Media.Control winrt-Windows.Storage.Streams winrt-Windows.Foundation winrt-Windows.Foundation.Collections

echo.
echo Done. You can now run start.bat
pause
