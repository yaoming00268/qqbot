@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"
title QQBot Studio

if not defined QQBOT_HOME set "QQBOT_HOME=%~dp0"
if "%QQBOT_HOME:~-1%"=="\" set "QQBOT_HOME=%QQBOT_HOME:~0,-1%"
set "QQBOT_STUDIO_EXE="

if defined QQBOT_RUNTIME (
    if exist "%QQBOT_RUNTIME%\qqbot_studio.exe" (
        set "QQBOT_STUDIO_EXE=%QQBOT_RUNTIME%\qqbot_studio.exe"
    )
)
if not defined QQBOT_STUDIO_EXE if exist "%~dp0target\release\qqbot_studio.exe" (
    set "QQBOT_STUDIO_EXE=%~dp0target\release\qqbot_studio.exe"
)
if not defined QQBOT_STUDIO_EXE if exist "%~dp0target\debug\qqbot_studio.exe" (
    set "QQBOT_STUDIO_EXE=%~dp0target\debug\qqbot_studio.exe"
)
if not defined QQBOT_STUDIO_EXE (
    set "_RT_DIR=%~dp0runtime\QQBot"
    set "QQBOT_RUNTIME_NAME="
    if exist "%~dp0runtime\active-runtime.txt" set /p "QQBOT_RUNTIME_NAME="<"%~dp0runtime\active-runtime.txt"
    if defined QQBOT_RUNTIME_NAME if exist "%~dp0runtime\%QQBOT_RUNTIME_NAME%\qqbot_studio.exe" set "_RT_DIR=%~dp0runtime\%QQBOT_RUNTIME_NAME%"
    if exist "%_RT_DIR%\qqbot_studio.exe" set "QQBOT_STUDIO_EXE=%_RT_DIR%\qqbot_studio.exe"
)

if not defined QQBOT_STUDIO_EXE (
    echo [ERROR] Native Rust GUI binary qqbot_studio.exe not found.
    echo Build it with: cargo build --release -p qqbot-studio
    pause
    exit /b 1
)

"%QQBOT_STUDIO_EXE%" --home "%QQBOT_HOME%" %*
set "QQBOT_EXIT=%ERRORLEVEL%"
if not "%QQBOT_EXIT%"=="0" (
    echo [ERROR] QQBot Studio exited with code %QQBOT_EXIT%.
    pause
)
exit /b %QQBOT_EXIT%
