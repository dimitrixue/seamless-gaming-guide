@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "release\win-unpacked\引路人.exe" (
  start "" "release\win-unpacked\引路人.exe"
) else (
  call npm start
)
