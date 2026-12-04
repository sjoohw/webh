@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY_CMD="
if defined PYTHON_BIN set "PY_CMD=%PYTHON_BIN%"
if not defined PY_CMD if exist ".venv\Scripts\python.exe" set "PY_CMD=.venv\Scripts\python.exe"
if not defined PY_CMD if exist ".venv\Scripts\pypy3.exe" set "PY_CMD=.venv\Scripts\pypy3.exe"
if not defined PY_CMD (
  where python >nul 2>&1 && set "PY_CMD=python"
)
if not defined PY_CMD (
  where py >nul 2>&1 && set "PY_CMD=py -3"
)

if not defined PY_CMD (
  echo [ERROR] Python 3.9+ not found. Create .venv or set PYTHON_BIN.
  pause
  exit /b 1
)

echo [SPICEmate] Using Python: %PY_CMD%
%PY_CMD% -m server.run

if errorlevel 1 (
  echo.
  echo [ERROR] Server exited with an error. Install deps: %PY_CMD% -m pip install -r requirements.txt
  pause
  exit /b 1
)
