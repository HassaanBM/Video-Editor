@echo off
setlocal enabledelayedexpansion
title Softcut - build installer
cd /d "%~dp0\.."

rem Set SOFTCUT_NONINTERACTIVE to anything to skip every `pause` below. Used
rem when app/publish.py runs this as a background job from inside the app
rem itself — a pause there would wait forever for a keypress nothing can
rem ever send, since there is no console attached to answer it.

rem ---------------------------------------------------------------------
rem  Parent build (default) or child build (`build.bat child`).
rem
rem  Parent is the full app - Brand, Design, the release builder - for your
rem  own machine. Child is what you hand to someone else: the same editor,
rem  following whatever brand you had configured at the moment you ran this,
rem  with none of the editing screens for it.
rem ---------------------------------------------------------------------
set EDITION=parent
if /i "%~1"=="child" set EDITION=child
if /i "%~1"=="parent" set EDITION=parent

echo.
echo   ===========================================================
echo      Softcut  -  build a standalone installer  ^(%EDITION%^)
echo   ===========================================================
echo.
echo   This does two things:
echo     1. PyInstaller bundles the app into dist\Softcut\
echo     2. Inno Setup wraps that into one Setup .exe in
echo        installer\output\
echo.
echo   Nothing here touches app data in %%LOCALAPPDATA%%\Softcut ^(except
echo   reading your Brand settings, for a child build - see below^), and
echo   nothing here is run by people who use the app - only by whoever
echo   is cutting a release.
echo.
if /i "%EDITION%"=="child" (
    echo   Building a CHILD release: Brand and Design will not be in the
    echo   built app, and it will ship with whatever your Brand screen is
    echo   set to right now. Set that up first if you have not already.
    echo.
)

rem ---------------------------------------------------------------------
rem  Virtual environment + build-only dependencies
rem ---------------------------------------------------------------------
if not exist ".venv\Scripts\python.exe" (
    echo   ERROR: no .venv here yet. Run run.bat once first so the app's
    echo       own dependencies are installed, then run this again.
    echo.
    if not defined SOFTCUT_NONINTERACTIVE pause
    exit /b 1
)
set PY=.venv\Scripts\python.exe

echo   Checking for PyInstaller...
"%PY%" -m pip show pyinstaller >nul 2>&1
if errorlevel 1 (
    echo   Installing PyInstaller ^(build-only, not needed to just run the app^)...
    "%PY%" -m pip install --quiet pyinstaller pyinstaller-hooks-contrib
    if errorlevel 1 (
        echo   ERROR: could not install PyInstaller. Check your internet connection.
        if not defined SOFTCUT_NONINTERACTIVE pause
        exit /b 1
    )
)

rem ---------------------------------------------------------------------
rem  Child build only: snapshot your current Brand settings into
rem  assets\brand-defaults\, and switch app\edition.py to "child" for the
rem  duration of this build - restored to "parent" at :cleanup below, on
rem  every exit path, by installer\set_edition.py (a real Python script,
rem  not a batch one-liner - see that file for why).
rem ---------------------------------------------------------------------
set DID_SWITCH_EDITION=0

if /i "%EDITION%"=="child" (
    echo.
    echo   Snapshotting your Brand settings for this release...
    if exist "assets\brand-defaults\brand.json" del /q "assets\brand-defaults\*.png" "assets\brand-defaults\*.json" "assets\brand-defaults\*.ttf" >nul 2>&1
    if exist "%LOCALAPPDATA%\Softcut\brand" (
        xcopy "%LOCALAPPDATA%\Softcut\brand\*" "assets\brand-defaults\" /y /q >nul
        echo   Brand settings copied from %LOCALAPPDATA%\Softcut\brand
    ) else (
        echo   You have not set up a Brand yet - this child build will use
        echo   the plain built-in look until you do and build again.
    )
    "%PY%" "installer\set_edition.py" child
    if errorlevel 1 goto :cleanup_fail
    set DID_SWITCH_EDITION=1
)

rem ---------------------------------------------------------------------
rem  PyInstaller: app + web/ + assets/fonts/ (+ assets/brand-defaults/ for
rem  a child build) + every Python dependency, as one onedir build at
rem  dist\Softcut\
rem ---------------------------------------------------------------------
echo.
echo   Building with PyInstaller ^(a few minutes^)...
echo.
"%PY%" -m PyInstaller softcut.spec --noconfirm
if errorlevel 1 (
    echo.
    echo   ERROR: PyInstaller build failed. The messages above say why.
    echo.
    goto :cleanup_fail
)

rem ---------------------------------------------------------------------
rem  Read the version straight out of app\version.py, so it is written in
rem  exactly one place in the whole project and the installer's filename
rem  and "Add or Remove Programs" entry can never drift out of sync with
rem  what the running app reports and what update.py compares against.
rem ---------------------------------------------------------------------
rem Note: %PY% is deliberately unquoted here. cmd's for/f command-mode
rem strips one leading/trailing quote pair from the whole backquoted string,
rem and a command that itself starts with a quote (`"%PY%" -c ...`) runs
rem straight into that and silently truncates. .venv\Scripts\python.exe has
rem no spaces, so leaving it unquoted sidesteps the bug entirely.
for /f "usebackq delims=" %%V in (`%PY% -c "from app.version import __version__; print(__version__)"`) do set APPVER=%%V
if "%APPVER%"=="" (
    echo   ERROR: could not read the version from app\version.py.
    goto :cleanup_fail
)
echo   Version: %APPVER%
> "installer\versioninfo.iss" echo #define MyAppVersion "%APPVER%"

rem ---------------------------------------------------------------------
rem  Inno Setup. Not assumed to be on PATH - it rarely is - so the usual
rem  install locations are checked directly, for both the 6.x and 7.x
rem  folder names Inno Setup has shipped under.
rem ---------------------------------------------------------------------
set ISCC=
where ISCC.exe >nul 2>&1 && for /f "delims=" %%P in ('where ISCC.exe') do set ISCC=%%P
if "%ISCC%"=="" if exist "%ProgramFiles%\Inno Setup 7\ISCC.exe" set ISCC=%ProgramFiles%\Inno Setup 7\ISCC.exe
if "%ISCC%"=="" if exist "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" set ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe
if "%ISCC%"=="" if exist "%ProgramFiles%\Inno Setup 6\ISCC.exe" set ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe

if "%ISCC%"=="" (
    echo.
    echo   ERROR: Inno Setup's ISCC.exe was not found. Install it from
    echo       https://jrsoftware.org/isdl.php and run this again, or
    echo       compile installer\softcut.iss by hand from the Inno Setup IDE.
    echo.
    goto :cleanup_fail
)
echo   Inno Setup: %ISCC%

echo.
echo   Compiling the installer...
echo.
if not exist "installer\output" mkdir "installer\output"
"%ISCC%" /DMyEdition=%EDITION% "installer\softcut.iss"
if errorlevel 1 (
    echo.
    echo   ERROR: Inno Setup failed. The messages above say why.
    echo.
    goto :cleanup_fail
)

if /i "%EDITION%"=="child" (
    set OUTFILE=installer\output\Softcut-Setup-%APPVER%.exe
) else (
    set OUTFILE=installer\output\Softcut-Setup-%APPVER%-full.exe
)

echo.
echo   -----------------------------------------------------------
echo   Done: !OUTFILE!
echo.
if /i "%EDITION%"=="child" (
    echo   This is the file to send someone. Running it needs no admin
    echo   rights on their end.
) else (
    echo   To release a CHILD build instead - the one you actually hand
    echo   out - run:   installer\build.bat child
)
echo.
echo   To publish an update: tag the commit v%APPVER%, publish a GitHub
echo   release at that tag, and attach the CHILD build's .exe to it.
echo   Softcut's own "Check for updates" reads the tag name, not the
echo   file - the attachment is only what the link takes people to.
echo   -----------------------------------------------------------
echo.
goto :cleanup_ok

:cleanup_fail
if "%DID_SWITCH_EDITION%"=="1" "%PY%" "installer\set_edition.py" parent >nul
if not defined SOFTCUT_NONINTERACTIVE pause
endlocal
exit /b 1

:cleanup_ok
if "%DID_SWITCH_EDITION%"=="1" (
    "%PY%" "installer\set_edition.py" parent >nul
    echo   app\edition.py restored to "parent" for this checkout.
    echo.
)
if not defined SOFTCUT_NONINTERACTIVE pause
endlocal
