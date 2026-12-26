@echo off
setlocal
cd /d "%~dp0..\..\.."
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -m games.slime_rancher2.tools.launch_live_guide %*
) else (
  python -m games.slime_rancher2.tools.launch_live_guide %*
)
if errorlevel 1 pause
endlocal
