@echo off
setlocal
set "server=%~dp0..\server"
if not exist "%server%\.venv\Scripts\python.exe" (
  echo Install the local environment as described in README.md.
  pause
  exit /b 1
)
"%server%\.venv\Scripts\python.exe" -I -B -X utf8 "%server%\prepare_documents.py"
if errorlevel 1 pause
