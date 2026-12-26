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

REM 优先使用仓库 .venv；只有回退到全局 python 时才校验其存在性。
REM 注意：Windows 的 where 不支持带反斜杠的相对路径（.venv\Scripts\python.exe 必返回 ERRORLEVEL=1），
REM 因此 .venv 存在时直接采用，绝不经过 where 校验，杜绝“有 .venv 却误报 Python not found”的 100% 误退出。
set PY=python
if exist ".venv\Scripts\python.exe" (
  set PY=.venv\Scripts\python.exe
) else (
  where python >nul 2>nul
  if errorlevel 1 (
    echo [ERROR] Python not found. Install Python 3.10+, or create .venv in this directory.
    pause
    exit /b 1
  )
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
