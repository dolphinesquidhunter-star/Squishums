@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo ========================================================================
echo   Dawn of Demise Bot - Safe Operational Shutdown
echo ========================================================================
echo Working folder: "%~dp0"
echo.

set "PY_CMD="

py -3 -c "import sys" >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=py -3"
) else (
    python -c "import sys" >nul 2>&1
    if not errorlevel 1 (
        set "PY_CMD=python"
    ) else (
        python3 -c "import sys" >nul 2>&1
        if not errorlevel 1 (
            set "PY_CMD=python3"
        )
    )
)

if not defined PY_CMD (
    echo [ERROR] Python 3 was not found in PATH on this Windows PC.
    pause
    exit /b 2
)

%PY_CMD% -m dod_bot_pkg.verify_launcher --dir "%~dp0." --stop-brain %*
set "EXIT_CODE=%errorlevel%"

echo.
pause
exit /b %EXIT_CODE%
