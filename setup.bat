@echo off
REM One-time setup for reviewbot on Windows. Safe to run again.
cd /d "%~dp0"
set "LOG=setup_log.txt"
set PYTHONUTF8=1
echo ==== reviewbot setup %DATE% %TIME% ==== > "%LOG%"

echo [1/6] Looking for Python...
set "PY="
py -3 -c "import sys" >nul 2>&1 && set "PY=py -3"
if not defined PY (
  python -c "import sys" >nul 2>&1
  if not errorlevel 1 set "PY=python"
)
if not defined PY if exist "%USERPROFILE%\anaconda3\python.exe" set "PY=%USERPROFILE%\anaconda3\python.exe"
if not defined PY (
  echo Python not found. >> "%LOG%"
  echo Python was not found. Install it from python.org, then run this again.
  pause
  exit /b 1
)
echo Using: %PY% >> "%LOG%"
%PY% --version >> "%LOG%" 2>&1

echo [2/6] Creating virtual environment (.venv)...
if not exist .venv\Scripts\python.exe (
  %PY% -m venv .venv >> "%LOG%" 2>&1
)
if not exist .venv\Scripts\python.exe (
  echo Could not create .venv >> "%LOG%"
  echo Could not create the virtual environment. See setup_log.txt
  pause
  exit /b 1
)

echo [3/6] Installing packages (takes a minute)...
.venv\Scripts\python -m pip install --upgrade pip >> "%LOG%" 2>&1
.venv\Scripts\python -m pip install -e ".[dev]" >> "%LOG%" 2>&1
echo pip exit code: %ERRORLEVEL% >> "%LOG%"

echo [4/6] Creating .env...
if not exist .env copy .env.example .env >> "%LOG%" 2>&1

echo [5/6] Running tests...
echo ==== TESTS ==== >> "%LOG%"
.venv\Scripts\python -m pytest -q >> "%LOG%" 2>&1
echo pytest exit code: %ERRORLEVEL% >> "%LOG%"

echo [6/6] Reviewing the sample diff (offline mode)...
echo ==== SAMPLE REVIEW ==== >> "%LOG%"
.venv\Scripts\reviewbot review --diff-file tests\fixtures\sample.diff --provider mock >> "%LOG%" 2>&1
echo reviewbot exit code: %ERRORLEVEL% >> "%LOG%"
echo ==== DONE ==== >> "%LOG%"

echo.
echo Done! Results are in setup_log.txt
pause
