@echo off
setlocal
cd /d "%~dp0"
echo Proxy Atlas - Windows desktop setup
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1"
if errorlevel 1 (
  echo.
  echo Setup failed. Read the error above and press any key.
  pause >nul
  exit /b 1
)
if not exist "%~dp0.venv\Scripts\pythonw.exe" (
  echo Could not find application Python runtime.
  pause
  exit /b 1
)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0launcher.pyw"
if errorlevel 1 (
  echo The application could not start.
  pause
  exit /b 1
)
exit /b 0
