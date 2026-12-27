---
name: setup-slime-rancher2
description: 引导 AI Agent 为玩家配置《史莱姆农场 2》引路人，支持「完整遥测模式（MelonLoader + Starlight + SR2ReadOnlyBridge.dll）」与「零 Mod 纯画面降级模式」两条路径。
---

# 史莱姆农场 2（slime_rancher2）初始化配置 Skill

## 安全与操作边界
- **先问模式、再动目录**：先确认用户要装「完整藏宝球 3D 导航（需 MelonLoader + Starlight）」还是「零 Mod 轻量纯画面模式（不改游戏目录）」。
- **不碰存档**：严禁修改游戏存档目录；若游戏 `Mods/` 已有旧版 `SR2ReadOnlyBridge.dll`，先备份为 `.bak`。

## 路径 A：完整遥测模式（支持 3D 藏宝球导航与实时背包）

### 第 1 步：探测游戏目录与前置运行库
1. 搜索 Steam / Xbox / Epic 目录中的 `SlimeRancher2.exe`。
2. 检查前置依赖：
   - **MelonLoader**（需先启动一次游戏让 MelonLoader 生成托管程序集，再关闭游戏）
   - **Starlight**（实测基线：SR2 1.3.0 + Starlight 4.0.4，用于读取 Newbucks、存档身份与藏宝球状态）
   - **.NET 6 SDK**（仅在从源码编译 DLL 时需要）
3. 若缺少 MelonLoader 或 Starlight，提示用户从官方发布页安装后再继续。

### 第 2 步：编译并部署 `SR2ReadOnlyBridge.dll`（写入前确认）
```powershell
dotnet build games/slime_rancher2/plugin/SR2ReadOnlyBridge.csproj "-p:GameDir=<史莱姆农场2目录>"
```
征得用户确认后，**仅**将生成的 `games/slime_rancher2/plugin/bin/Debug/net6.0/SR2ReadOnlyBridge.dll` 复制到 `<史莱姆农场2目录>\Mods\`（不要把工程源码或知识库放进游戏目录）。

### 第 3 步：启动并验活快照通道
1. 打开游戏载入存档（建议使用无边框窗口），插件会以原子写入刷新 `%LOCALAPPDATA%\YinLuRen\sr2\snapshot.json`。
2. 启动引路人（桌面版 `引路人.exe` 或 `.\.venv\Scripts\python.exe -m games.slime_rancher2.tools.launch_live_guide`）。
3. 运行内置检查命令：
   ```powershell
   .\.venv\Scripts\python.exe -m games.slime_rancher2.tools.launch_live_guide --check
   ```
4. 确认输出 `healthy=True` 且 `snapshot_fresh=True`（刷新间隔在 3 秒内）。

## 路径 B：零 Mod 纯画面模式（不想装 MelonLoader 时）
1. 无需改动任何游戏文件。
2. 确保已在引路人「设置中心」配置支持图像理解的 AI 模型，并在「定制引路人」开启 **语音需要时自动看游戏画面**。
3. 打开游戏并启动 `引路人.exe`，手动在首页选中「史莱姆农场 2」，即可直接用随行百科、语音 `F1` 按需看图答疑与 `Alt+G` 本地攻略指引。
