@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if exist "dist\引路人\引路人.exe" (
    start "" "dist\引路人\引路人.exe" %*
    exit /b
)
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" -m core.desktop_app %*
) else (
    start "" pythonw.exe -m core.desktop_app %*
)
