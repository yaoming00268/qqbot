@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0"
call "%~dp0_resolve_runtime.bat" osu QQBot.exe
if errorlevel 1 (
    echo Runtime missing.
    pause
    exit /b 1
)
start "" /b "%QQBOT_RESOLVED_EXE%" --home "%~dp0." --module osu-live start
