@echo off
REM ============================================================
REM  Find a real Python interpreter and return its FULL PATH.
REM
REM  Why: the launchers used to hardcode ..\chgnet_env\python\python.exe
REM  and fall back to the bare word "python". That breaks whenever
REM  (a) the embedded environment was moved/removed, or
REM  (b) cmd cannot search PATH (e.g. PATH contains a stray quote),
REM  which shows up as '"python" is not recognized'.
REM  Resolving an absolute path sidesteps both problems.
REM
REM  Order of preference:
REM    1. %VASP_PREP_PYTHON%                  (explicit override)
REM    2. python_path.txt in the repo root    (one line, full path)
REM    3. ..\chgnet_env\python\python.exe     (old bundled environment)
REM    4. registry: HKCU, then HKLM PythonCore ExecutablePath
REM    5. py.exe -3 launcher -> sys.executable
REM    6. where python                        (first hit on PATH)
REM    7. common install folders
REM
REM  Reads nothing, writes nothing. ASCII-only on purpose:
REM  cmd reads .bat files in the ANSI code page.
REM ============================================================
setlocal EnableExtensions
set "ROOT=%~dp0.."
set "FOUND="

REM ---- 1) explicit override ----------------------------------
if defined VASP_PREP_PYTHON if exist "%VASP_PREP_PYTHON%" set "FOUND=%VASP_PREP_PYTHON%"
if defined FOUND goto :emit

REM ---- 2) python_path.txt (one line, may be quoted) ----------
if exist "%ROOT%\python_path.txt" (
  for /f "usebackq delims=" %%L in ("%ROOT%\python_path.txt") do (
    if not defined FOUND if exist "%%~L" set "FOUND=%%~L"
  )
)
if defined FOUND goto :emit

REM ---- 3) old bundled embedded environment -------------------
if exist "%ROOT%\..\chgnet_env\python\python.exe" set "FOUND=%ROOT%\..\chgnet_env\python\python.exe"
if defined FOUND goto :emit

REM ---- 4) registry installs (per-user first) -----------------
for /f "tokens=2,*" %%A in ('reg query "HKCU\Software\Python\PythonCore" /s /v ExecutablePath 2^>nul ^| findstr /i /c:"ExecutablePath"') do (
  if not defined FOUND if exist "%%B" set "FOUND=%%B"
)
if defined FOUND goto :emit
for /f "tokens=2,*" %%A in ('reg query "HKLM\Software\Python\PythonCore" /s /v ExecutablePath 2^>nul ^| findstr /i /c:"ExecutablePath"') do (
  if not defined FOUND if exist "%%B" set "FOUND=%%B"
)
if defined FOUND goto :emit

REM ---- 5) py.exe launcher ------------------------------------
if exist "%SystemRoot%\py.exe" (
  for /f "usebackq delims=" %%P in (`"%SystemRoot%\py.exe" -3 -c "import sys;print(sys.executable)" 2^>nul`) do (
    if not defined FOUND if exist "%%~P" set "FOUND=%%~P"
  )
)
if defined FOUND goto :emit

REM ---- 6) whatever "where" can see ---------------------------
REM Each hit is executed once: the Microsoft Store alias under
REM ...\WindowsApps\ only opens the Store and fails this check,
REM so it is skipped instead of becoming the chosen interpreter.
for /f "usebackq delims=" %%P in (`where python 2^>nul`) do (
  if not defined FOUND if exist "%%~P" (
    "%%~P" -c "import sys" >nul 2>&1 && set "FOUND=%%~P"
  )
)
if defined FOUND goto :emit

REM ---- 7) common folders -------------------------------------
if exist "D:\Scientific Exploration Tools\Python\python.exe" set "FOUND=D:\Scientific Exploration Tools\Python\python.exe"
if defined FOUND goto :emit
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if not defined FOUND if exist "%%~fD\python.exe" set "FOUND=%%~fD\python.exe"
if defined FOUND goto :emit
for /d %%D in ("%ProgramFiles%\Python3*") do if not defined FOUND if exist "%%~fD\python.exe" set "FOUND=%%~fD\python.exe"
if defined FOUND goto :emit
for /d %%D in ("C:\Python3*") do if not defined FOUND if exist "%%~fD\python.exe" set "FOUND=%%~fD\python.exe"

:emit
if not defined FOUND (
  endlocal
  exit /b 1
)
endlocal & set "PY=%FOUND%"
exit /b 0
