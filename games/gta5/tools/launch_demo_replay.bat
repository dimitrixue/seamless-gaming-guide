@echo off
cd /d "%~dp0..\..\.."
python -m games.gta5.tools.demo_replay %*
exit /b %ERRORLEVEL%
