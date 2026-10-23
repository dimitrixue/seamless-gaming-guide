@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "ELECTRON_RUN_AS_NODE="
if defined HTTPS_PROXY set "ELECTRON_GET_USE_PROXY=true"
if defined HTTP_PROXY set "ELECTRON_GET_USE_PROXY=true"
where node.exe >nul 2>nul
if errorlevel 1 (
  if exist "release\win-unpacked\引路人.exe" (
    echo [提示] 未找到 Node.js，改为启动现有打包版本。
    start "" "release\win-unpacked\引路人.exe"
    exit /b
  )
  echo [错误] 请先安装 Node.js 22.12 或更高版本，再重新启动。
  goto :failed
)
where npm.cmd >nul 2>nul
if errorlevel 1 (
  echo [错误] 找不到 npm，请重新安装 Node.js 后重试。
  goto :failed
)

if not exist "node_modules\.bin\electron-vite.cmd" (
  echo [1/3] 首次启动，正在安装依赖，请保持联网……
  call npm.cmd ci --include=dev --no-audit --no-fund
  if errorlevel 1 goto :failed
)
if not exist "node_modules\electron\dist\electron.exe" (
  echo [1/3] 正在下载 Electron 桌面运行时，请稍候……
  node node_modules\electron\install.js
  if errorlevel 1 goto :failed
)

echo [2/3] 正在构建桌面界面……
call npm.cmd run build
if errorlevel 1 goto :failed

echo [3/3] 正在打开引路人……
call npm.cmd start
if errorlevel 1 goto :failed
exit /b 0

:failed
echo.
echo 启动失败，请查看上方报错。按任意键关闭此窗口。
pause >nul
exit /b 1
