@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHON=%~dp0backend\.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Backend virtual environment was not found. From the project folder run:
    echo   py -3.12 -m venv backend\.venv
    echo   backend\.venv\Scripts\python.exe -m pip install -e "./backend[parsing]"
    pause
    exit /b 1
)

"%PYTHON%" "%~dp0scripts\start_local.py" %*
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" pause
exit /b %RESULT%
