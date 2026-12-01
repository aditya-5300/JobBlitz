@echo off
title Naukri SSO Login Launcher
cd /d "%~dp0"
echo ===================================================
echo Launching Naukri SSO Login in Microsoft Edge / Chrome...
echo ===================================================
if exist "%~dp0\.venv\Scripts\python.exe" (
    "%~dp0\.venv\Scripts\python.exe" -m src.core.user_cli src.automation.sso_manager --platform naukri %*
) else (
    uv run python -m src.core.user_cli src.automation.sso_manager --platform naukri %*
)
if errorlevel 1 (
    echo.
    echo [ERROR] SSO Login failed or exited with error code %errorlevel%.
)
pause
