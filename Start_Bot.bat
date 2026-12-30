@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo ========================================================================
echo   Dawn of Demise Bot - Operational Brain Launcher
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
    echo Ensure Python 3.10+ is installed with "Add Python to PATH" enabled.
    echo.
    pause
    exit /b 2
)

if not exist "%~dp0dod_bot_pkg\verify_launcher.py" (
    echo [ERROR] Could not find "dod_bot_pkg\verify_launcher.py" in "%~dp0".
    echo Run this batch file from your DodBot project folder.
    echo.
    pause
    exit /b 2
)

%PY_CMD% -m dod_bot_pkg.verify_launcher --dir "%~dp0." --start-brain --require-existing-db %*
set "EXIT_CODE=%errorlevel%"

echo.
if "%EXIT_CODE%"=="0" (
    echo ========================================================================
    echo   BotBrain is running safely with kill switch engaged.
    echo   Next in Mudlet 5.0.2: #botconnect  then  #botstart  ^(stop: #botstop^)
    echo   Use Stop_Bot.bat for safe shutdown.
    echo ========================================================================
) else (
    echo [ERROR] BotBrain failed pre-flight or startup ^(exit code %EXIT_CODE%^).
)
echo.
pause
exit /b %EXIT_CODE%
