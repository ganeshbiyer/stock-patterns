@echo off
rem run.bat - Stock Patterns Scanner launcher for Windows
rem
rem Usage:
rem   run.bat              Start the web dashboard (default) at http://localhost:8081/
rem   run.bat app          Same as above
rem   run.bat scan         Run the daily scan from the command line
rem   run.bat install      Create .venv / install dependencies (add --force to reinstall)
rem
rem On every start it checks .venv: creates it if missing or broken, and runs
rem pip install -r requirements.txt when requirements.txt changed since the
rem last install (tracked in .venv\.requirements.sha256).
rem
rem Env: set PYTHON=C:\path\to\python.exe to pick the interpreter for .venv.

setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
set "VENV_DIR=%ROOT_DIR%\.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "REQ_FILE=%ROOT_DIR%\requirements.txt"
set "STAMP=%VENV_DIR%\.requirements.sha256"
set "PORT=8081"

rem UTF-8 everywhere (the Windows default code page breaks on non-ASCII text)
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "STOCKPATTERNS_LAUNCHER=run.bat"

set "MODE=%~1"
if "%MODE%"=="" set "MODE=app"

if /i "%MODE%"=="app" goto :mode_app
if /i "%MODE%"=="scan" goto :mode_scan
if /i "%MODE%"=="install" goto :mode_install
echo Usage: run.bat [app^|scan^|install]
echo   app      Start the web dashboard (default)
echo   scan     Run the daily scan to refresh Forming / Breakout / Played Out state
echo   install  Create .venv / install dependencies (add --force to reinstall)
exit /b 1

:mode_app
call :ensure_venv || exit /b 1
:app_loop
echo Starting Stock Patterns dashboard -^> http://localhost:%PORT%/
"%VENV_PY%" "%ROOT_DIR%\serve.py" %PORT%
rem serve.py exits with code 3 when it needs a restart (data folder changed)
if "%ERRORLEVEL%"=="3" (
  echo [run.bat] Restarting the server...
  goto :app_loop
)
exit /b %ERRORLEVEL%

:mode_scan
call :ensure_venv || exit /b 1
echo Running Stock Patterns daily scan...
"%VENV_PY%" "%ROOT_DIR%\src\scanners\run_daily_screens.py"
exit /b %ERRORLEVEL%

:mode_install
call :ensure_venv || exit /b 1
if /i "%~2"=="--force" goto :install_now
call :req_hash
set "OLD="
if exist "%STAMP%" set /p OLD=<"%STAMP%"
if "!OLD!"=="!HASH!" (
  echo [run.bat] .venv is up to date. Use "run.bat install --force" to reinstall.
  exit /b 0
)
:install_now
call :install_deps
exit /b %ERRORLEVEL%

rem ---------------------------------------------------------------------------
:ensure_venv
call :venv_ok
if not errorlevel 1 goto :check_stamp
if exist "%VENV_DIR%" (
  echo [run.bat] .venv is broken - moved or Python removed. Recreating it.
  rmdir /s /q "%VENV_DIR%"
)
set "MADE="
if defined PYTHON call :try_python "%PYTHON%"
for %%C in ("py -3.14" "py -3.13" "py -3.12" "py -3.11" "py -3.10" "python" "python3") do (
  if not defined MADE call :try_python %%~C
)
if not defined MADE (
  echo [run.bat] Could not create .venv. Install Python 3.10 or newer from
  echo           https://www.python.org/downloads/ and tick "Add python.exe to PATH",
  echo           or set PYTHON=C:\path\to\python.exe
  exit /b 1
)
call :install_deps
exit /b %ERRORLEVEL%

:check_stamp
call :req_hash
set "OLD="
if exist "%STAMP%" set /p OLD=<"%STAMP%"
if not "!OLD!"=="!HASH!" (
  echo [run.bat] requirements.txt changed since the last install.
  call :install_deps
  exit /b !ERRORLEVEL!
)
exit /b 0

:try_python
rem %* is the interpreter command, e.g. "py -3.12" or "python"
if "%~1"=="" exit /b 1
%* -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if errorlevel 1 exit /b 1
for /f "delims=" %%V in ('%* -V 2^>^&1') do echo [run.bat] Creating .venv with %* - %%V
%* -m venv "%VENV_DIR%" >nul 2>&1
call :venv_ok
if errorlevel 1 (
  echo [run.bat] %* has no working venv module; trying the next Python.
  if exist "%VENV_DIR%" rmdir /s /q "%VENV_DIR%"
  exit /b 1
)
set "MADE=1"
exit /b 0

:venv_ok
if not exist "%VENV_PY%" exit /b 1
"%VENV_PY%" -c "import sys" >nul 2>&1
exit /b %ERRORLEVEL%

:req_hash
set "HASH="
for /f "usebackq delims=" %%H in (`call "%VENV_PY%" -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "%REQ_FILE%"`) do set "HASH=%%H"
exit /b 0

:install_deps
echo [run.bat] Installing dependencies from requirements.txt - first time can take a few minutes...
"%VENV_PY%" -m pip install --upgrade pip
if errorlevel 1 exit /b 1
"%VENV_PY%" -m pip install -r "%REQ_FILE%"
if errorlevel 1 (
  echo [run.bat] pip install failed. See the messages above.
  exit /b 1
)
call :req_hash
> "%STAMP%" echo !HASH!
echo [run.bat] Dependencies installed.
exit /b 0
