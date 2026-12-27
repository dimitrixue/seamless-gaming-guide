---
name: setup-gta5
description: 引导 AI Agent 为玩家初始化配置《GTA V 故事模式》引路人遥测插件（ScriptHookV + ScriptHookVDotNet3 + GTAVTelemetryServer.dll），严守故事模式单机红线并完成 --diagnose 验活。
---

# GTA V 故事模式（gta5）初始化配置 Skill

## 硬性安全红线（执行前必须向用户明示）
- **严禁进入 GTA Online（线上模式）**：安装 ScriptHookV / ScriptHookVDotNet 后**绝对不可**登录 GTA Online，否则可能触发官方封号；仅限离线 **故事模式（Story Mode）** 使用。
- **不碰存档、写入前确认**：探测到游戏目录并准备复制 DLL 前，必须列出精确目标路径请用户确认，已有同名文件先备份 `.bak`。
- **默认只读**：插件默认只读采集，仅在玩家明确点选路点时设置地图导航标记。

## 执行流程

### 第 1 步：探测 GTA V 安装目录与版本
1. 搜索 Steam / Epic / Rockstar Games 目录中的 `GTA5.exe` 或 `GTA5_Enhanced.exe`（同时确认是 Legacy 版还是 Enhanced 版）。
2. 检查目录内是否已安装基础运行库：
   - `ScriptHookV.dll` + `dinput8.dll`
   - `ScriptHookVDotNet.asi` + `ScriptHookVDotNet3.dll`
   - `scripts/` 目录
3. 若缺少 ScriptHookV / ScriptHookVDotNet3，告知用户从各自官方发布页下载对应游戏版本的运行库放入游戏根目录（Agent 严禁代下未验证二进制）。

### 第 2 步：编译并部署 `GTAVTelemetryServer.dll`（写入前确认）
1. 源码位于 [games/gta5/mod/GTAVTelemetryServer.cs](../../games/gta5/mod/GTAVTelemetryServer.cs)。
2. 定位本机 .NET Framework 编译器（`csc.exe`，通常在 `C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe` 或 VS Build Tools）。
3. 引用游戏目录下的 `ScriptHookVDotNet3.dll` 及系统 `System.Drawing.dll`、`System.Web.Extensions.dll` 编译为 `GTAVTelemetryServer.dll`：
   ```powershell
   & "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /target:library /out:build\GTAVTelemetryServer.dll /r:"<GTA5目录>\ScriptHookVDotNet3.dll" /r:System.Drawing.dll /r:System.Web.Extensions.dll games\gta5\mod\GTAVTelemetryServer.cs
   ```
4. 征得用户确认后，将 `GTAVTelemetryServer.dll` 复制到 `<GTA5目录>\scripts\GTAVTelemetryServer.dll`。

### 第 3 步：运行内置诊断工具验活
1. 建议用户以 **无边框窗口** 启动 **GTA V 故事模式** 并进入自由探索或任务可操控画面。
2. 启动引路人（桌面版 `引路人.exe` 或命令行 `.\.venv\Scripts\python.exe games/gta5/tools/launch_live_guide.py`）。
3. 执行内置诊断核验组件、窗口、服务连通性与遥测频率：
   ```powershell
   .\.venv\Scripts\python.exe games/gta5/tools/launch_live_guide.py --diagnose --game-dir "<GTA5目录>"
   ```
4. 确认 `GET http://127.0.0.1:17890/health` 中 `gta5` 在线且 `GET /api/v1/state/gta5` 返回有效帧。

### 第 4 步：关键交互提醒
- 自由探索按 `Alt+H`（GTA5 默认兼容小键盘 `Num 2`）打开 240 个收集点路点选择器；进入任务后自动切换为任务金牌条件与红线简报。
- 如使用旧版文件桥模式，启动游戏前可设环境变量 `GTAV_COPILOT_FILE_BRIDGE=1`。
- 如需恢复进入 GTA Online，请提醒用户先移出 `dinput8.dll`、`ScriptHookV.dll`、`ScriptHookVDotNet.asi` 与 `scripts/` 目录。
