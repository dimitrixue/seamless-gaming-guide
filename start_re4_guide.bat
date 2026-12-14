@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if exist "D:\Anaconda\python.exe" (
    set "PYTHON_EXE=D:\Anaconda\python.exe"
    set "PATH=D:\Anaconda;D:\Anaconda\Library\bin;D:\Anaconda\Scripts;%PATH%"
) else (
    set "PYTHON_EXE=python"
)

cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" set "PYTHON_EXE=%CD%\.venv\Scripts\python.exe"
title RE4 Seamless Gaming Guide
"%PYTHON_EXE%" -m games.re4_remake.tools.launch_live_guide %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Launcher exited with code %EXIT_CODE%.
    echo %* | findstr /C:"--once" >nul
    if errorlevel 1 pause
)
exit /b %EXIT_CODE%
