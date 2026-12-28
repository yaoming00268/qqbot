@echo off
rem Shared runtime resolver for QQBot launchers.
rem Usage: call "%~dp0_resolve_runtime.bat" <role> <frozen_exe> [rust_exe]
rem Sets: QQBOT_HOME, QQBOT_RESOLVED_KIND (rust|frozen|source|error), QQBOT_RESOLVED_EXE, QQBOT_RESOLVED_ERR

set "QQBOT_RESOLVED_KIND="
set "QQBOT_RESOLVED_EXE="
set "QQBOT_RESOLVED_ERR="
set "_REQ_ROLE=%~1"
set "_REQ_EXE=%~2"
set "_REQ_RUST=%~3"

if not defined QQBOT_HOME set "QQBOT_HOME=%~dp0."

if not "%_REQ_ROLE%"=="osu" (
    if "%QQBOT_USE_SOURCE%"=="1" goto :RESOLVE_SOURCE
    if "%QQBOT_PREFER_PYTHON%"=="1" goto :RESOLVE_SOURCE
)

if defined QQBOT_RUNTIME goto :EXPLICIT_RUNTIME

if not "%_REQ_RUST%"=="" (
    if exist "%~dp0target\release\%_REQ_RUST%" (
        set "QQBOT_RESOLVED_KIND=rust"
        set "QQBOT_RESOLVED_EXE=%~dp0target\release\%_REQ_RUST%"
        goto :RESOLVE_OK
    )
    if exist "%~dp0src\rust_cli\target\release\%_REQ_RUST%" (
        set "QQBOT_RESOLVED_KIND=rust"
        set "QQBOT_RESOLVED_EXE=%~dp0src\rust_cli\target\release\%_REQ_RUST%"
        goto :RESOLVE_OK
    )
)

set "_RT_DIR=%~dp0runtime\QQBot"
set "QQBOT_RUNTIME_NAME="
if exist "%~dp0runtime\active-runtime.txt" set /p "QQBOT_RUNTIME_NAME="<"%~dp0runtime\active-runtime.txt"
if defined QQBOT_RUNTIME_NAME if exist "%~dp0runtime\%QQBOT_RUNTIME_NAME%\%_REQ_EXE%" set "_RT_DIR=%~dp0runtime\%QQBOT_RUNTIME_NAME%"
if exist "%_RT_DIR%\%_REQ_EXE%" (
    set "QQBOT_RESOLVED_KIND=frozen"
    set "QQBOT_RESOLVED_EXE=%_RT_DIR%\%_REQ_EXE%"
    goto :RESOLVE_OK
)

if "%_REQ_ROLE%"=="osu" (
    set "QQBOT_RESOLVED_KIND=error"
    set "QQBOT_RESOLVED_ERR=QQBot runtime not found."
    exit /b 1
)

:RESOLVE_SOURCE
if defined QQBOT_PYTHON if exist "%QQBOT_PYTHON%" (
    set "QQBOT_RESOLVED_KIND=source"
    set "QQBOT_RESOLVED_EXE=%QQBOT_PYTHON%"
    goto :RESOLVE_OK
)
where python >nul 2>nul
if errorlevel 1 (
    set "QQBOT_RESOLVED_KIND=error"
    set "QQBOT_RESOLVED_ERR=[ERROR] No compiled runtime or Python environment found. Set QQBOT_PYTHON or install Python in PATH."
    exit /b 1
)
set "QQBOT_PYTHON=python"
set "QQBOT_RESOLVED_KIND=source"
set "QQBOT_RESOLVED_EXE=python"
goto :RESOLVE_OK

:EXPLICIT_RUNTIME
set "QQBOT_RUNTIME=%QQBOT_RUNTIME:/=\%"
if "%QQBOT_RUNTIME:~1,2%"==":\" goto :CHECK_EXPLICIT_RUNTIME
if "%QQBOT_RUNTIME:~0,2%"=="\\" goto :CHECK_EXPLICIT_RUNTIME
echo [ERROR] QQBOT_RUNTIME must be an absolute directory. 1>&2
set "QQBOT_RESOLVED_KIND=error"
exit /b 1

:CHECK_EXPLICIT_RUNTIME
if not exist "%QQBOT_RUNTIME%\%_REQ_EXE%" (
    echo [ERROR] QQBOT_RUNTIME does not contain %_REQ_EXE%. 1>&2
    set "QQBOT_RESOLVED_KIND=error"
    exit /b 1
)
set "QQBOT_RESOLVED_KIND=frozen"
set "QQBOT_RESOLVED_EXE=%QQBOT_RUNTIME%\%_REQ_EXE%"

:RESOLVE_OK
exit /b 0
