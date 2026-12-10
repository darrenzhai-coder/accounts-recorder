@echo off
rem ===========================================================================
rem  Account-book generator launcher.
rem
rem  IMPORTANT: this file is intentionally ASCII-ONLY.
rem  A .bat containing non-ASCII text is parsed by cmd.exe using the OEM code
rem  page *before* chcp takes effect, which splits lines at multi-byte
rem  boundaries and produces bogus commands such as
rem      '...echo' is not recognized as an internal or external command
rem  so the server line never runs. All Chinese messages are printed by Python
rem  (see tools/open_browser.py and webapp/server.py) instead.
rem ===========================================================================
setlocal
cd /d "%~dp0"

set "PORT=8021"
if not "%~1"=="" set "PORT=%~1"

set "PY=python"

%PY% --version >nul 2>&1
if errorlevel 1 (
  echo [x] Python was not found on PATH.
  echo     Install Python 3.10+ ^(https://www.python.org/downloads/^)
  echo     and tick "Add python.exe to PATH" during setup.
  pause
  exit /b 1
)

%PY% -c "import openpyxl" >nul 2>&1
if errorlevel 1 (
  echo [i] Missing dependency: openpyxl. Installing now ...
  %PY% -m pip install openpyxl
  if errorlevel 1 (
    echo [x] Install failed. Run this manually:
    echo       python -m pip install openpyxl
    pause
    exit /b 1
  )
)

echo ===========================================================================
echo   Account-book generator
echo   Local address : http://127.0.0.1:%PORT%/
echo   All parsing and output happen on this machine. No network, no upload.
echo   Press Ctrl+C to stop the server.
echo ===========================================================================
echo.

rem Open the browser only AFTER the port answers, otherwise the user sees a
rem "cannot reach this site" page and thinks the system failed to start.
start "" /b %PY% "tools\open_browser.py" %PORT%

%PY% -m webapp.server --port %PORT%
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" (
  echo.
  echo [x] Server exited with code %RC%.
  echo     Common cause: port %PORT% is already in use.
  echo     Try another port, e.g.  start.bat 8030
)
pause
exit /b %RC%
