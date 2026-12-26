@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "TEMP=%~dp0.local\runtime\temp"
set "TMP=%TEMP%"
set "TMPDIR=%TEMP%"
if not exist "%TEMP%\" mkdir "%TEMP%" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
  echo Set up desktop\.venv first. See README.md.
  goto failed
)
".venv\Scripts\python.exe" -I -B launch_desktop.py
if errorlevel 1 goto failed
endlocal
exit /b 0

:failed
rem Keep an interactive window open. timeout exits when input is redirected.
"%SystemRoot%\System32\timeout.exe" /t -1 2>nul
exit /b 1
