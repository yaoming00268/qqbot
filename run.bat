@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
title QQBot Core

call "%~dp0_resolve_runtime.bat" core QQBot.exe qqbot_core.exe
if errorlevel 1 (
    if defined QQBOT_RESOLVED_ERR (
        echo %QQBOT_RESOLVED_ERR%
        pause
    )
    exit /b 1
)

if "%QQBOT_RESOLVED_KIND%"=="source" (
    "%QQBOT_RESOLVED_EXE%" -X utf8 -u src\main.py --home "%QQBOT_HOME%\." %*
) else (
    "%QQBOT_RESOLVED_EXE%" --home "%QQBOT_HOME%\." %*
)

set "QQBOT_EXIT=%ERRORLEVEL%"
if not "%QQBOT_EXIT%"=="0" (
    echo [ERROR] Bot exited with code %QQBOT_EXIT%.
    pause
)
exit /b %QQBOT_EXIT%
