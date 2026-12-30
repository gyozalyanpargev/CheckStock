@echo off
setlocal
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"
title CheckStock

if exist ".venv\Scripts\python.exe" goto install
echo Creating virtual environment...
py -3 -m venv .venv >nul 2>nul
if not exist ".venv\Scripts\python.exe" python -m venv .venv
if not exist ".venv\Scripts\python.exe" goto nopython

:install
".venv\Scripts\python.exe" -c "import sys; sys.exit(sys.version_info < (3, 11))"
if errorlevel 1 goto nopython
echo Checking dependencies...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto nodeps

".venv\Scripts\python.exe" run.py %*
if errorlevel 1 pause
exit /b

:nopython
echo.
echo Python 3.11 or newer is required: https://www.python.org/downloads/
echo If you have just installed it, delete the .venv folder and run start.bat again.
pause
exit /b 1

:nodeps
echo.
echo Failed to install dependencies. Check the internet connection and try again.
pause
exit /b 1
