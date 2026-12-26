@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "TEMP=%~dp0.local\runtime\temp"
set "TMP=%TEMP%"
set "TMPDIR=%TEMP%"
if not exist "%TEMP%\" mkdir "%TEMP%" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
  echo Set up desktop\.venv first. See README.md.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -I -B launch_desktop.py
if errorlevel 1 (
  pause
  exit /b 1
)
endlocal
