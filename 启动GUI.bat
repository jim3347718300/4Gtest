@echo off
setlocal EnableExtensions
title 4G GUI Launcher

rem Always run from the project directory (works after moving the folder).
set "ROOT=%~dp0"
cd /d "%ROOT%"

rem The automated tests use offscreen mode; never inherit that into the real GUI.
set "QT_QPA_PLATFORM="

rem Keep the console/logs in UTF-8; the GUI itself writes logs/gui.log in UTF-8.
set "PYTHONUTF8=1"

rem ---------------------------------------------------------------------------
rem Locate Python and pythonw.exe
rem ---------------------------------------------------------------------------
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python was not found in PATH.
    echo Install Python 3.10+ and enable "Add Python to PATH".
    echo.
    pause
    exit /b 1
)

set "PYTHONW=pythonw"
for /f "usebackq delims=" %%P in (`python -c "import pathlib,sys;print(pathlib.Path(sys.executable).with_name('pythonw.exe'))"`) do set "PYTHONW=%%P"
if not exist "%PYTHONW%" set "PYTHONW=python"

rem ---------------------------------------------------------------------------
rem Check / install runtime dependencies (PyQt5 + pypdfium2)
rem   Offline first: drop the wheels into tools\wheels to install without network.
rem ---------------------------------------------------------------------------
python -c "import PyQt5, pypdfium2" >nul 2>nul
if errorlevel 1 (
    if exist "%ROOT%tools\wheels\*.whl" (
        echo [INFO] Trying offline wheels in tools\wheels ...
        python -m pip install --no-index --find-links "%ROOT%tools\wheels" -r "%ROOT%requirements.txt"
    )
    python -c "import PyQt5, pypdfium2" >nul 2>nul
    if errorlevel 1 (
        echo [WARN] Runtime dependency missing, installing from the network ...
        python -m pip install -r "%ROOT%requirements.txt"
    )
    python -c "import PyQt5, pypdfium2" >nul 2>nul
    if errorlevel 1 (
        echo.
        echo [ERROR] Dependency installation failed. Check the network and pip output.
        pause
        exit /b 1
    )
)

rem Validate imports before hiding the console window.
python -c "import gui.app" >nul 2>nul
if errorlevel 1 (
    echo [ERROR] GUI entry check failed.
    echo Run this file with --console to see the full traceback:
    echo     "%~nx0" --console
    echo.
    pause
    exit /b 1
)

if /i "%~1"=="--check" (
    echo Python:
    python --version
    echo PyQt5     : OK
    echo pypdfium2 : OK
    echo GUI       : OK
    exit /b 0
)

if /i "%~1"=="--console" goto :run_console

rem ---------------------------------------------------------------------------
rem Normal one-click launch: detached pythonw.exe, no console window
rem ---------------------------------------------------------------------------
del /q "%ROOT%gui_stdout.log" 2>nul
del /q "%ROOT%gui_stderr.log" 2>nul
start "" /b "%PYTHONW%" -m gui > "%ROOT%gui_stdout.log" 2> "%ROOT%gui_stderr.log"

rem Give Qt a moment to create the window, then report a startup failure if any.
timeout /t 3 /nobreak >nul
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*-m gui*' -and ($_.Name -eq 'pythonw.exe' -or $_.Name -eq 'python.exe') }; if (-not $p) { exit 1 }" >nul 2>nul
if errorlevel 1 (
    echo [WARN] The GUI did not stay running.
    if exist "%ROOT%gui_stderr.log" (
        echo ----- gui_stderr.log -----
        type "%ROOT%gui_stderr.log"
        echo --------------------------
        pause
    ) else (
        echo No error log was produced.
        echo Try console mode: "%~nx0" --console
        pause
    )
    exit /b 1
)
exit /b 0

rem ---------------------------------------------------------------------------
rem Diagnostic mode: keep a console attached and show all errors
rem ---------------------------------------------------------------------------
:run_console
echo Starting GUI in console mode. Close the GUI window to return here.
python -m gui
if errorlevel 1 (
    echo.
    echo [ERROR] GUI exited with an error. The traceback is shown above.
    pause
)
exit /b %errorlevel%
