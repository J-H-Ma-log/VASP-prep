@echo off
REM ============================================================
REM  Start the local VASP-prep web UI.
REM  ASCII-only on purpose: cmd reads .bat in the ANSI code page,
REM  so Chinese text here would be garbled on some machines.
REM  All Chinese messages are printed by Python.
REM ============================================================
chcp 65001 >nul
cd /d "%~dp0"

REM Let tools\detect_python.bat find a real interpreter (full path).
REM Never rely on the bare word "python": it fails when PATH is odd.
call "%~dp0tools\detect_python.bat"
if not defined PY goto :nopython

echo [1/2] Python: %PY%
"%PY%" -c "import sys; print('      version', sys.version.split()[0])" || goto :err

echo [2/2] Starting local server (http://127.0.0.1:8765) ...
"%PY%" "%~dp0webui_launcher.py"
if errorlevel 1 goto :err
goto :eof

:nopython
echo [1/2] Python: not found
echo.
echo [ERROR] No Python interpreter was found.
echo   Install Python 3.11+ from https://www.python.org/downloads/
echo   and tick "Add python.exe to PATH" during setup, or pick one:
echo     - write the full path of python.exe into python_path.txt
echo       next to this file (one line), or
echo     - set an environment variable:
echo         VASP_PREP_PYTHON=C:\path\to\python.exe
echo.
echo   Hint: if "python" works in a normal window but not here, your PATH
echo         probably contains a stray quote character; cmd then stops
echo         searching the rest of PATH.
echo.
pause
goto :eof

:err
echo.
echo [ERROR] Failed to start. Please send the messages above to me.
echo   - "No module named vasp_core": make sure this file is inside vasp-prep
echo   - port busy: edit [ui] port in vasp-prep.toml
echo.
pause
