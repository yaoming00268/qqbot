@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0"

call "%~dp0_resolve_runtime.bat" voice QQBot.exe
if errorlevel 1 (
    if defined QQBOT_RESOLVED_ERR echo %QQBOT_RESOLVED_ERR% 1>&2
    exit /b 1
)

if "%QQBOT_RESOLVED_KIND%"=="source" (
    "%QQBOT_RESOLVED_EXE%" -X utf8 src\voice_cli.py --home "%QQBOT_HOME%" %*
) else (
    "%QQBOT_RESOLVED_EXE%" --home "%QQBOT_HOME%" --module voice %*
)
exit /b %ERRORLEVEL%
