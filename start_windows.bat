@echo off
setlocal
cd /d "%~dp0"

curl.exe --fail --silent --max-time 2 http://127.0.0.1:8501/_stcore/health >nul 2>&1
if not errorlevel 1 goto dashboard_ready

set "PYTHON="
if exist ".venv\Scripts\python.exe" set "PYTHON=%CD%\.venv\Scripts\python.exe"
if not defined PYTHON (
    for /f "delims=" %%I in ('where.exe python 2^>nul') do (
        if not defined PYTHON if /I not "%%~dpI"=="%LOCALAPPDATA%\Microsoft\WindowsApps\" set "PYTHON=%%I"
    )
)
if not defined PYTHON (
    for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do set "PYTHON=%%I"
)
if not defined PYTHON (
    echo ERROR: Python 3 was not found. Install Python or create the project .venv.
    pause
    exit /b 1
)
if not exist "%PYTHON%" (
    echo ERROR: The selected Python executable does not exist: "%PYTHON%"
    pause
    exit /b 1
)

"%PYTHON%" -c "import streamlit" >nul 2>&1
if errorlevel 1 (
    echo ERROR: Streamlit is not installed for "%PYTHON%".
    echo Install the project dependencies with:
    echo "%PYTHON%" -m pip install -r requirements.txt
    pause
    exit /b 1
)

netstat -ano | findstr /R /C:":8501 .*LISTENING" >nul
if not errorlevel 1 (
    echo ERROR: Port 8501 is in use, but no healthy dashboard answered there.
    echo Close the process using port 8501 or change the configured port.
    pause
    exit /b 1
)

echo Starting dashboard with "%PYTHON%"...
start "Crypto Short Dashboard" cmd.exe /k ""%PYTHON%" -m streamlit run "%~dp0app.py" --server.address 127.0.0.1 --server.port 8501"
set /a WAIT_COUNT=0

:wait_for_dashboard
curl.exe --fail --silent --max-time 2 http://127.0.0.1:8501/_stcore/health >nul 2>&1
if not errorlevel 1 goto dashboard_ready
set /a WAIT_COUNT+=1
if %WAIT_COUNT% geq 30 goto dashboard_failed
powershell.exe -NoProfile -Command "Start-Sleep -Seconds 1"
goto wait_for_dashboard

:dashboard_ready
echo Dashboard is ready at http://127.0.0.1:8501
echo Use the dashboard Start button to run the single-instance paper engine.
echo Mainnet trading remains disabled.
start "" "http://127.0.0.1:8501"
exit /b 0

:dashboard_failed
echo ERROR: Dashboard did not become healthy within 30 seconds.
echo Check the "Crypto Short Dashboard" console for the startup error.
pause
exit /b 1
