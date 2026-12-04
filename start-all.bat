@echo off
setlocal
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-all.ps1"
if errorlevel 1 (
  echo Startup failed. See the message above and logs directory.
  pause
  exit /b 1
)
exit /b 0
