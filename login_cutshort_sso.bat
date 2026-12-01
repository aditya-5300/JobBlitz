@echo off
title Cutshort.io SSO Login Launcher
cd /d "%~dp0"
echo ===================================================
echo Launching Cutshort.io SSO Login in Microsoft Edge / Chrome...
echo ===================================================
if exist "%~dp0\.venv\Scripts\python.exe" (
    "%~dp0\.venv\Scripts\python.exe" -m src.core.user_cli src.automation.sso_manager --platform cutshort %*
) else (
    uv run python -m src.core.user_cli src.automation.sso_manager --platform cutshort %*
)
if errorlevel 1 (
    echo.
    echo [ERROR] SSO Login failed or exited with error code %errorlevel%.
)
pause
