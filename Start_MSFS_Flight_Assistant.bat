@echo off
setlocal EnableExtensions
title MSFS 2024 Flight Assistant Setup
cd /d "%~dp0"

 echo.
echo ================================================
echo       MSFS 2024 FLIGHT ASSISTANT
echo ================================================
 echo.

if not exist "msfs_line_guard.py" (
    echo ERROR: msfs_line_guard.py was not found in this folder.
    echo Put this BAT file in the same folder as msfs_line_guard.py.
    echo.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/4] Creating a private Python environment...
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 -m venv .venv
    ) else (
        where python >nul 2>nul
        if errorlevel 1 (
            echo ERROR: Python 3 was not found.
            echo Install Python 3 from https://www.python.org/downloads/windows/
            echo During installation, enable "Add Python to PATH".
            echo Then run this BAT file again.
            echo.
            pause
            exit /b 1
        )
        python -m venv .venv
    )
    if errorlevel 1 goto :failed
) else (
    echo [1/4] Existing private Python environment found.
)

set "PY=.venv\Scripts\python.exe"

echo [2/4] Updating pip...
"%PY%" -m pip install --upgrade pip
if errorlevel 1 goto :failed

echo [3/4] Installing application dependencies...
"%PY%" -m pip install tkintermapview Pillow SimConnect
if errorlevel 1 goto :failed

echo [4/4] Starting MSFS 2024 Flight Assistant...
echo Keep MSFS 2024 running for live SimConnect data.
 echo.
"%PY%" -u msfs_line_guard.py
set "APP_EXIT=%ERRORLEVEL%"
if not "%APP_EXIT%"=="0" (
    echo.
    echo The application exited with error code %APP_EXIT%.
    echo The error output is shown above.
    echo.
    pause
    exit /b %APP_EXIT%
)
exit /b 0

:failed
echo.
echo SETUP FAILED. Check the error above.
echo Make sure you have an internet connection and a working Python 3 installation.
echo.
pause
exit /b 1
