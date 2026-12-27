---
name: setup-bannerlord2
description: 引导 AI Agent 为玩家免 Visual Studio 自动构建并部署《骑马与砍杀 2：霸主》只读 C# SubModule，配置启动器勾选并验证大地图/战场遥测。
---

# 骑马与砍杀 2：霸主（bannerlord2）初始化配置 Skill

## 安全与操作边界
- **写入前确认目录**：自动探测 `Mount & Blade II Bannerlord` 安装路径后，必须向用户确认 `-GameDir` 与目标 `<游戏目录>\Modules\BannerlordGuideTelemetry\` 再运行部署脚本。
- **不碰存档与核心模块**：绝不修改 `Native`、`SandBox`、`StoryMode` 等官方模块或 `Documents\Mount and Blade II Bannerlord\Game Saves` 存档目录；若已有旧版 `BannerlordGuideTelemetry`，先提示备份。
- **单机只读**：`BannerlordGuideTelemetry` 仅读取大地图/战场/家族经济状态，不改任何数值或外交/战斗结果。

## 执行流程

### 第 1 步：探测骑砍 2 游戏安装目录
搜索 Steam / Epic / GOG 常见库路径中的 `Mount & Blade II Bannerlord`（核验特征：存在 `bin\Win64_Shipping_Client\TaleWorlds.MountAndBlade.dll` 与 `Modules\Native\`）。

### 第 2 步：免 VS 一键构建并部署 SubModule（执行前征得用户确认）
仓库内置了免 Visual Studio、免管理员权限的构建部署脚本 [games/bannerlord2/tools/deploy_submodule.ps1](../../games/bannerlord2/tools/deploy_submodule.ps1)，会自动拉取最小 Roslyn 与 `net472` 参考程序集并同步最小文件到 `Modules\BannerlordGuideTelemetry\`：

```powershell
powershell -ExecutionPolicy Bypass -File games/bannerlord2/tools/deploy_submodule.ps1 -GameDir "<骑砍2安装目录>"
```

若本机已安装 .NET SDK 也可在 `games/bannerlord2/submodule/` 用 `dotnet build -p:GameDir="<骑砍2安装目录>"` 构建。

### 第 3 步：在游戏启动器启用模块
明确引导用户完成以下 2 步（游戏内配置不可跳过）：
1. 打开骑砍 2 官方 Launcher → 切到 **Mods** 标签页。
2. 勾选 **BannerlordGuideTelemetry**（放在官方 `Native / SandBox / StoryMode` 模块之后），将游戏显示模式设为 **无边框窗口** 后进入单人战役存档。

### 第 4 步：验证遥测直推与离线适配器
1. 先跑离线样例帧自检（确保本地适配器无误）：
   ```powershell
   .\.venv\Scripts\python.exe -m games.bannerlord2.adapter --source games/bannerlord2/fixtures/sample_campaign.json --once
   ```
2. 启动「引路人」桌面 App（`引路人.exe`）或 `start_bannerlord2_guide.bat`，进游戏大地图移动几步。
3. 核验 `GET http://127.0.0.1:17890/health` 与 `GET http://127.0.0.1:17890/api/v1/state/bannerlord2`，确认大地图模式约 `1 Hz`、战场模式约 `4 Hz` 刷新，桌面端自动切换为「羊皮纸与锻铁鎏金」主题。

### 第 5 步：常见问题速查
- **Launcher 里看不到模块或启动崩溃**：核对 `<游戏目录>\Modules\BannerlordGuideTelemetry\SubModule.xml` 与 `bin\Win64_Shipping_Client\BannerlordGuideTelemetry.dll` 是否存在；检查 DLL 是否被 Windows 标记拦截（可执行 `Unblock-File`）。
- **需排查原始数据**：按 [games/bannerlord2/submodule/README.md](../../games/bannerlord2/submodule/README.md) 打开 `dump_state=true` 使用文件桥接调试模式。
