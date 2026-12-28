@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"

call "%~dp0_resolve_runtime.bat" cli QQBotCLI.exe qqbot_cli.exe
if errorlevel 1 (
    if defined QQBOT_RESOLVED_ERR echo %QQBOT_RESOLVED_ERR% 1>&2
    exit /b 1
)

if "%QQBOT_RESOLVED_KIND%"=="source" (
    "%QQBOT_RESOLVED_EXE%" -X utf8 src\console_tools\cli.py --home "%QQBOT_HOME%\." %*
) else (
    "%QQBOT_RESOLVED_EXE%" --home "%QQBOT_HOME%\." %*
)
exit /b %ERRORLEVEL%
