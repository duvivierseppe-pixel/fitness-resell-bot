@echo off
setlocal
set PYTHONIOENCODING=utf-8
set "SCRIPT_DIR=%~dp0"
set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"

if not exist "%PY_EXE%" (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        echo %%I | findstr /I /V "WindowsApps" >nul && set "PY_EXE=%%I"
    )
)

if not exist "%PY_EXE%" (
    echo Python is niet gevonden. Installeer Python 3.12 via: winget install Python.Python.3.12
    pause
    exit /b 1
)

"%PY_EXE%" "%SCRIPT_DIR%bot.py" %*
endlocal
