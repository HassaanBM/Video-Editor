@echo off
setlocal enabledelayedexpansion
title Softcut
cd /d "%~dp0"

echo.
echo   ===========================================================
echo      Softcut  -  local speech cleanup for talking-head video
echo   ===========================================================
echo.
echo   Keep this window open while you use the app.
echo   When you are done, close this window or press Ctrl+C.
echo.

rem ---------------------------------------------------------------------
rem  Already running? Starting a second copy would fail with an unhelpful
rem  "address already in use" and the window would shut before it is read.
rem ---------------------------------------------------------------------
set PORT=8777
netstat -ano | findstr /c:"LISTENING" | findstr /c:":%PORT% " >nul 2>&1
if not errorlevel 1 (
    rem  Note: no "!" in echoed text - delayed expansion swallows it.
    echo   ERROR: port %PORT% is already in use - Softcut is probably running.
    echo.
    echo       Try your browser at  http://127.0.0.1:%PORT%/
    echo       If that is a different program, change "port" in:
    echo       %LOCALAPPDATA%\Softcut\settings.json
    echo.
    pause
    exit /b 1
)

rem ---------------------------------------------------------------------
rem  Virtual environment
rem ---------------------------------------------------------------------
if not exist ".venv\Scripts\python.exe" (
    echo   Creating virtual environment...
    py -3 -m venv .venv 2>nul
    if not exist ".venv\Scripts\python.exe" python -m venv .venv
    if not exist ".venv\Scripts\python.exe" (
        echo.
        echo   ERROR: could not create a virtual environment.
        echo       Install Python 3.10 or newer from
        echo       https://www.python.org/downloads/
        echo       and tick "Add python.exe to PATH" during setup.
        echo.
        pause
        exit /b 1
    )
)

set PY=.venv\Scripts\python.exe

rem ---------------------------------------------------------------------
rem  Dependencies - reinstalled only when requirements.txt changes
rem ---------------------------------------------------------------------
set STAMP=.venv\.deps-ok
set NEED_INSTALL=1
if exist "%STAMP%" (
    for /f "delims=" %%H in ('certutil -hashfile requirements.txt SHA256 ^| findstr /r "^[0-9a-f]"') do set CUR=%%H
    set /p OLD=<"%STAMP%"
    if "!CUR!"=="!OLD!" set NEED_INSTALL=0
)

if "!NEED_INSTALL!"=="1" (
    echo   Installing dependencies ^(first run takes a few minutes^)...
    echo.
    "%PY%" -m pip install --upgrade pip --quiet
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo   ERROR: dependency install failed. The messages above say why.
        echo       A firewall or proxy blocking pypi.org is the usual cause.
        echo.
        pause
        exit /b 1
    )
    for /f "delims=" %%H in ('certutil -hashfile requirements.txt SHA256 ^| findstr /r "^[0-9a-f]"') do echo %%H>"%STAMP%"
    "%PY%" -m pip freeze > requirements.lock.txt
    echo.
    echo   Dependencies installed. Wrote requirements.lock.txt
    echo.
)

rem ---------------------------------------------------------------------
rem  Run in the foreground so this window stays attached to the server
rem ---------------------------------------------------------------------
echo   Starting Softcut...
echo.
rem -u keeps output unbuffered, so the address shows the moment it is ready
rem rather than sitting in a buffer until the server stops.
"%PY%" -u -m app.main %*
set EXITCODE=!errorlevel!

echo.
echo   -----------------------------------------------------------
if "!EXITCODE!"=="0" (
    echo   Softcut has stopped. You can close this window.
) else (
    echo   ERROR: Softcut stopped with exit code !EXITCODE!.
    echo       Scroll up - the reason is in the messages above.
)
echo   -----------------------------------------------------------
echo.
pause
endlocal
