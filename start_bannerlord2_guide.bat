@echo off
REM ============================================================
REM  Seamless Guide - Mount & Blade II: Bannerlord one-click launcher
REM  Usage: start_bannerlord2_guide.bat [direct|bridge]
REM    direct = C# SubModule pushes telemetry directly (default)
REM    bridge = file bridge debug mode (SubModule dump_state=true)
REM ============================================================
setlocal
cd /d "%~dp0"

set MODE=%~1
if "%MODE%"=="" set MODE=direct

REM 优先使用仓库 .venv；只有全局 python 可用时才回退（修复只有 .venv 时误退出的问题）
if exist ".venv\Scripts\python.exe" (
  set PY=.venv\Scripts\python.exe
) else (
  set PY=python
)

where %PY% >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found. Install Python 3.10+, or create .venv in this directory.
  pause
  exit /b 1
)

if /i "%MODE%"=="bridge" (
  echo [START] bridge mode (SubModule dump_state=true)
  %PY% -m games.bannerlord2.tools.launch_live_guide --mode bridge
) else (
  echo [START] direct mode (C# SubModule -> 127.0.0.1:17890)
  %PY% -m games.bannerlord2.tools.launch_live_guide --mode direct
)

pause
endlocal
