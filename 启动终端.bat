@echo off
REM ============================================================
REM  VASP prep - terminal version (double-click to run)
REM  ASCII-only on purpose (see start_webui.bat header).
REM ============================================================
chcp 65001 >nul
cd /d "%~dp0"

call "%~dp0tools\detect_python.bat"
if not defined PY goto :nopython

echo [1/2] Python: %PY%
"%PY%" -c "import sys; print('      version', sys.version.split()[0])" || goto :err

echo [2/2] Starting terminal mode ...
"%PY%" "%~dp0chat_launcher.py"
if errorlevel 1 goto :err
goto :eof

:nopython
echo [1/2] Python: not found
echo.
echo [ERROR] No Python interpreter was found.
echo   Install Python 3.11+ from https://www.python.org/downloads/
echo   or write the full path of python.exe into python_path.txt
echo   (next to this file), or set VASP_PREP_PYTHON=... .
echo.
pause
goto :eof

:err
echo.
echo [ERROR] Failed to start. Please send the message above to me.
pause
