@echo off
title OmniStream Video Downloader
cd /d "%~dp0"
echo ========================================
echo   Starting OmniStream Video Downloader
echo ========================================
echo.

rem Call the venv's python.exe directly. "activate.bat" stores the folder the
rem venv was created in, so it silently stops working after the project folder
rem is moved or renamed, and the wrong Python (without Streamlit) gets used.
set "PY=%~dp0venv\Scripts\python.exe"

if not exist "%PY%" (
    echo Creating a virtual environment, this only happens once...
    py -3 -m venv venv 2>nul || python -m venv venv
    if not exist "%PY%" (
        echo Could not create the virtual environment. Install Python 3.11 or newer from python.org.
        pause
        exit /b 1
    )
    "%PY%" -m pip install --upgrade pip
    "%PY%" -m pip install -r requirements.txt
    "%PY%" -m playwright install chromium
)

rem Full PC version: any folder, any file size, permanent history.
set "OMNISTREAM_MODE=pc"
"%PY%" -m streamlit run app.py
pause
