---
name: setup-re4-remake
description: 引导 AI Agent 为玩家初始化配置《生化危机 4 重制版》引路人遥测插件（REFramework + re4_telemetry.lua），并在实机中验证遥测与语音链路。
---

# 生化危机 4 重制版（re4_remake）初始化配置 Skill

## 安全与操作边界
- **先探测、后确认、再复制**：扫描 Steam 库找到 `RESIDENT EVIL 4 BIOHAZARD RE4` 目录（含 `re4.exe`）后，必须把目标路径列给用户确认，再写入文件。
- **绝不触碰存档**：不读取或修改 Steam `remote/2050650` 存档目录；若目标已存在旧版 `re4_telemetry.lua`，先备份为 `.bak`。
- **只读原则**：仅部署仓库内只读遥测脚本 [games/re4_remake/lua/re4_telemetry.lua](../../games/re4_remake/lua/re4_telemetry.lua)。

## 执行流程

### 第 1 步：探测 RE4 游戏安装目录
在常见 Steam 库路径搜索 `re4.exe`（例如 `C:\Program Files (x86)\Steam\steamapps\common\RESIDENT EVIL 4 BIOHAZARD RE4` 及其他盘符 `SteamLibrary\steamapps\common\...`），也可检查 `RE4_TELEMETRY_SOURCE` 环境变量或向用户询问实际路径。

### 第 2 步：检查 REFramework 前置依赖
检查 `<RE4目录>\dinput8.dll` 是否存在：
- **已存在**：继续下一步。
- **不存在**：明确告知用户需先从官方开源发布页（`praydog/REFramework`）下载 `RE4.zip`，将其中 `dinput8.dll` 解压到 `<RE4目录>` 根目录；**不要**帮用户从不明第三方站点下载 DLL。

### 第 3 步：部署只读遥测 Lua 脚本（写入前先征得用户确认）
将本仓 [games/re4_remake/lua/re4_telemetry.lua](../../games/re4_remake/lua/re4_telemetry.lua) 复制到：
`<RE4目录>\reframework\autorun\re4_telemetry.lua`

> 说明：如使用便携版 `dist\引路人`，源文件位于 `dist\引路人\games\re4_remake\lua\re4_telemetry.lua`。

### 第 4 步：启动游戏与引路人验活
1. 建议用户在 RE4 画面设置中开启 **无边框窗口**，并载入任意存档进入可操控画面。
2. 检查 `<RE4目录>\reframework\data\telemetry_state.json` 是否生成且时间戳在持续刷新。
3. **源码版可单帧核验**：
   ```powershell
   .\.venv\Scripts\python.exe -m games.re4_remake.adapter --source "<RE4目录>\reframework\data\telemetry_state.json" --once
   ```
4. 启动「引路人」桌面 App（`引路人.exe` 会在后台按 `manifest.json` 的 `poll_adapter: Re4RemakeAdapter` 自动轮询，**不要**同时另开 `start_re4_guide.bat` 导致双轮询冲突）。
5. 查询 `GET http://127.0.0.1:17890/health` 或查看桌面端首页卡片，确认 `re4_remake` 显示 **实机已连** 且刷新率 > `1.0 Hz`。

### 第 5 步：常见问题速查
- **`telemetry_state.json` 没生成**：游戏内按 `Insert` 打开 REFramework 菜单，检查 ScriptRunner 是否报错或 `re4_telemetry.lua` 放错到了 `plugins/` 而非 `autorun/`。
- **自动探测不到路径**：在 `.env` 或系统环境变量设置 `RE4_TELEMETRY_SOURCE=<绝对路径>\reframework\data\telemetry_state.json`。
- **暂停菜单里看不到背包物品**：属于 RE4 引擎暂停态保护（正常现象），切回实机画面 0.5 秒自动恢复。
