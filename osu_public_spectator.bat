@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0"
call "%~dp0_resolve_runtime.bat" osu QQBot.exe
if errorlevel 1 (
    echo %QQBOT_RESOLVED_ERR%
    pause
    exit /b 1
)
"%QQBOT_RESOLVED_EXE%" --home "%~dp0." --module osu-spectator start --unmute-own --follow-bound-game
set "QQBOT_EXIT=%ERRORLEVEL%"
echo.
echo Spectator ended with code %QQBOT_EXIT%. Check output above.
pause >nul
exit /b %QQBOT_EXIT%
