# BannerlordGuideTelemetry —— 骑砍 2 只读遥测 C# SubModule

> 纯只读采集、主线程零阻塞、切场景零幽灵引用。遥测直接推送统一服务
> `http://127.0.0.1:17890/api/v1/telemetry`（TelemetryFrame v1.0），无需 Python 桥接。

## 文件结构

| 文件 | 职责 |
| :--- | :--- |
| `SubModule.xml` | 模块清单（依赖 Native / SandBoxCore / Sandbox / StoryMode） |
| `GuideSubModule.cs` | `MBSubModuleBase` 入口：注册 CampaignBehavior、注入 MissionLogic、启动/停止发布线程 |
| `CampaignTelemetryBehavior.cs` | 大地图 1Hz 采集（家族/任务/部队/封地/外交/附近敌意部队/跑商/同伴雷达/围城态） |
| `BattleTelemetryMissionLogic.cs` | 战场 4Hz / 城内 1Hz 采集（场景、3D 坐标朝向、自身与坐骑血量、敌我伤亡、敌方兵种占比、精英单位） |
| `TelemetryPublisher.cs` | 有界队列 + 后台线程 POST（超时 800ms，失败静默退避 10s）+ 可选落盘调试 |
| `TelemetryJson.cs` | TelemetryFrame v1.0 组装器（战役阶段 1~6 映射、Z-up 坐标、extensions 扁平化契约） |
| `BannerlordGuideTelemetry.csproj` | SDK 风格工程（自动定位骑砍 2 DLL，`Private=false` 不复制游戏 DLL） |

## 一键构建 + 部署

```powershell
powershell -ExecutionPolicy Bypass -File games/bannerlord2/tools/deploy_submodule.ps1 -GameDir "D:\SteamLibrary\steamapps\common\Mount & Blade II Bannerlord"
```

- 自动下载 Roslyn + net472 参考程序集到 `%LOCALAPPDATA%\BannerlordGuideTelemetryToolchain`（免 VS / 免管理员）；
- 只把 3 个最小文件同步到 `<游戏>\Modules\BannerlordGuideTelemetry\`，不复制游戏 DLL、不留构建垃圾；
- 也可用 `dotnet build -p:GameDir="..."`（需 .NET Framework 4.7.2 目标包）。

## 配置（`Modules/BannerlordGuideTelemetry/BannerlordGuideTelemetry.Settings.json`）

```json
{
  "server_url": "http://127.0.0.1:17890",
  "enabled": true,
  "dump_state": false,
  "dump_path": "",
  "campaign_interval_sec": 1.0,
  "mission_interval_sec": 0.25,
  "nearby_radius": 12.0
}
```

- 键名必须使用 snake_case（与 `TelemetryConfig` 的 `[JsonProperty]` 映射严格一致），模板见
  `games/bannerlord2/submodule/BannerlordGuideTelemetry.Settings.example.json`；
- `dump_state: true` 时把最近一帧（标准 TelemetryFrame v1.0）写到 `%LOCALAPPDATA%\BannerlordGuideTelemetry\telemetry_state.json`，
  可用 `python -m games.bannerlord2.adapter --source <该文件>` 做离线文件桥接联调（adapter 对 v1.0 帧直接透传校验）。

## 安全与性能纪律（对齐 AGENTS.md）

- **纯只读**：不修改存档/金钱/属性/任务旗标；所有 TaleWorlds API 访问外层 `try/catch`；
- **主线程零阻塞**：`OnTick` 只组装轻量 JSON 入队（`TryAdd` 满则丢弃），网络/磁盘全在后台线程；
- **读档/切主菜单安全**：发布队列与取消令牌是可变字段，`Start()` 每次重建全新队列，
  `OnGameEnd` 的 `Stop()` 只结束当前一轮消费，读档后遥测自动恢复（不再被 `CompleteAdding()` 永久封口）；
- **战斗内零重负载**：战役宏观上下文（任务/经济/部队）进入战场任务时只计算一次并缓存，
  跑商参谋 30s、同伴雷达 60s 节流缓存，不再在游戏主线程高频全量扫表；
- **防幽灵实体**：`OnGameEnd` 停止发布线程并清空缓存；采集器不缓存任何游戏对象引用；
- **诚实上报**：拿不到的字段置 `null` 且对应 `capabilities.*=false`；大地图 `z=0`（Position2D），
  战役阶段映射为整数 `1~6`（`campaign_day` 单独放 `extensions`），与 `games/bannerlord2/adapter.py` 完全一致；
- **区域约定**：大地图 `zone_id=calradia_map`、地图级围城 `siege_zone`、战场 `battle_zone`、
  城内为定居点 `StringId`；沙盒/无主线任务时按阶段/模式合成确定性目标 ID
  （`stage_1_rebuild`~`stage_6_conquest` / `battle_active` / `siege_active`）保证 0ms L1 稳定命中。
