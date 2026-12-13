@echo off
setlocal
title Meetup Point Finder
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 goto :nopython

py -c "import flask, requests" >nul 2>nul
if errorlevel 1 (
    echo First run: installing required files, please wait...
    py -m pip install --quiet --disable-pip-version-check -r requirements.txt
)

echo Starting the Meetup Point Finder...
echo Your browser will open in a moment.
echo.
py webapp.py
goto :done

:nopython
echo Python is not installed on this computer.
echo.
echo 1. Open https://www.python.org/downloads/
echo 2. Download and run the installer.
echo 3. On the first screen, tick "Add python.exe to PATH".
echo 4. Then double-click this file again.
echo.

:done
echo.
echo The app has stopped. You can close this window.
pause
