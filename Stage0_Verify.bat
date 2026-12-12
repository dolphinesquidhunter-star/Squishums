@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo ========================================================================
echo   Dawn of Demise Bot - Stage 0 Read-Only Verification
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

if not exist "%~dp0stage0_verify.py" (
    echo [ERROR] Could not find "stage0_verify.py" in "%~dp0".
    echo Place both "Stage0_Verify.bat" and "stage0_verify.py" in the same bot folder.
    echo.
    pause
    exit /b 2
)

%PY_CMD% "%~dp0stage0_verify.py" --dir "%~dp0"
set "EXIT_CODE=%errorlevel%"

echo.
echo ========================================================================
echo   Verification finished (exit code %EXIT_CODE%).
echo   Report file: "%~dp0Stage0_Verification_Report.txt"
echo ========================================================================
echo.
pause
exit /b %EXIT_CODE%
