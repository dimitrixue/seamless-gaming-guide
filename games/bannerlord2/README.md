# 骑马与砍杀 2：霸主 (`bannerlord2`) 适配器

面向 **C# SubModule**（TaleWorlds Engine，`Z-up` 右手坐标系，`unit=meter`，`yaw_zero=north_+y`）的遥测接入。

## 一键启动

```bat
:: 仓库根目录（与 start_re4_guide.bat 同级）
start_bannerlord2_guide.bat            :: direct 模式：C# SubModule 直推统一服务（默认）
start_bannerlord2_guide.bat bridge     :: bridge 模式：文件桥接调试（SubModule dump_state=true）
```

自动拉起统一服务（`127.0.0.1:17890`）+ 风格化 HUD（读取本目录 `ui_theme.json`「羊皮纸与锻铁鎏金」换肤）+ CLI。
HUD 全局热键与公共悬浮窗一致（`Alt+G` 渐进式指引 / `Alt+H` 全收集导航 / `F8` 识图 / `F9` 提问纠偏 / `F10` 显隐）。

## 目录结构

| 路径 | 内容 |
| :--- | :--- |
| `fixtures/` | 两份脱敏样例帧（大地图 `sample_campaign.json`、战场 `sample_battle.json`），已通过 `schemas/telemetry.schema.json` 校验 |
| `knowledge/` | 标准 6+1 知识包（14 阶段节点 / 18 战术卡 / 393 定居点 POI / 394 中文地名 / 17 高危兵种图鉴 / 25 个多源页面），详见 [knowledge/README.md](knowledge/README.md) |
| `submodule/` | 只读遥测 C# SubModule 源码（`BannerlordGuideTelemetry`），详见 [submodule/README.md](submodule/README.md) |
| `tools/` | 构建部署（`deploy_submodule.ps1` / `build_submodule.ps1`）、骨架导入（`import_skeleton.py`）、实时引导启动器（`launch_live_guide.py`） |

## 双通道接入（与全组统一服务 `127.0.0.1:17890` 对齐）

- **方式 A（推荐）**：`games/bannerlord2/submodule/` 的 C# 工程 `BannerlordGuideTelemetry` 在游戏内组装标准
  `TelemetryFrame v1.0` JSON，直接 `POST /api/v1/telemetry`（后台线程，失败静默退避）。
- **方式 B（文件桥接/调试）**：SubModule 可选落盘 `telemetry_state.json`（原始快照格式，见下），由
  `python -m games.bannerlord2.adapter --source <file> [--server ...] [--interval ...]` 轮询转换并推流；
  `--once` 只转换一帧并打印标准信封，用于离线校验。

## 多上下文模式 (`session.mode`)

| mode | 场景 | 坐标来源 | 备注 |
| :--- | :--- | :--- | :--- |
| `campaign_map` | 大地图行军/经商/外交 | `MobileParty.MainParty.Position2D`（`z=0`） | 1Hz 节流 |
| `battle` | 野外/攻城战场 | `Agent.Main.Position`（3D）+ 朝向 + 自身/坐骑血量 | 4Hz 节流 |
| `siege` | 大地图围城期 | `Position2D` + `siege_state` 摘要 | 攻城器械/破口进度 |
| `settlement` | 进城逛街/竞技场 | 场景 3D 坐标 | 贸易/工坊参谋 |
| `main_menu` | 主菜单 | 无 | 清理幽灵实体 |

## 战役阶段映射 (`region.chapter` = 整数 1~6，防剧透门控用)

| chapter | 阶段名 | 判定 |
| :---: | :--- | :--- |
| 1 | 开局流民与家族重建 | 0 级家族 |
| 2 | 雇佣兵与经济起飞 | 1~2 级家族 |
| 3 | 效忠封臣与领地运营 | 3 级家族 |
| 4 | 自立建国与外交扩张 | 4 级家族（未递交龙旗） |
| 5 | 龙旗主线与阴谋决战 | 4 级家族且已递交龙旗/阴谋激活 |
| 6 | 攻城略地与统一卡拉迪亚 | 5~6 级家族 |

`campaign_day`（实际游戏天数）放入 `extensions.campaign_day`，**不**用作 `region.chapter`。

## `extensions` 扁平化契约（适配 `core/guide_agent.py:_summarize_extensions()`）

- **标量**：`campaign_day`、`clan_tier`、`campaign_stage`、`season_day`、`party_size`、`party_limit`、
  `party_morale`、`food_days`、`daily_gold_change`、`conspiracy_strength`、`party_wounded_ratio`
- **浅字典（≤8 标量、不含 `name` 键）**：`fief_alert`（最低忠诚城/治安/存粮）、`siege_state`
  （是否围城/攻城器械/城墙破口）、`battle_summary`（敌我存活伤亡/地形/敌方骑兵占比）、
  `trade_tip`（实时差价商路 Top 商品）、`party_composition`（步/弓/骑/弓骑占比）
- **命名列表（≤12 项，元素 `{"name": ...}`）**：`troop_roster`（`名称 x数量`）、`active_wars`
  （`与X交战（战力比 0.91）`）、`active_quests`（`任务名(剩N天)`）、`companion_radar`

## 文件桥接原始快照格式（`telemetry_state.json`）

见 `fixtures/sample_campaign.json`（大地图态）与 `fixtures/sample_battle.json`（战场态）两份脱敏样例。
核心顶层键：`timestamp` / `transport` / `mode` / `campaign`（家族与部队经济标量） / `position` /
`heading_yaw_deg` / `health`+`max_health`+`mount_hp` / `quest`+`active_quests` / `settlement`+`scene` /
`troop_roster` / `nearby_hostiles` / `allies` / `nearby_interactables` / `active_wars` / `fief_alert` /
`siege_state` / `battle_summary` / `trade_tip` / `companion_radar` / `error`。

拿不到的字段必须置 `null` 且对应 `capabilities.*=false`（adapter 会诚实计算），严禁编造默认值。

## SubModule 构建与部署（免 VS / 免管理员）

```powershell
powershell -ExecutionPolicy Bypass -File games/bannerlord2/tools/deploy_submodule.ps1 -GameDir "D:\SteamLibrary\steamapps\common\Mount & Blade II Bannerlord"
```

自动下载 Roslyn + net472 参考程序集，只把最小文件同步到 `<游戏>\Modules\BannerlordGuideTelemetry\`；
配置项（服务地址、采样间隔、`dump_state` 调试开关）见 [submodule/README.md](submodule/README.md)。

## 知识包与覆盖率

```powershell
.\.venv\Scripts\python.exe -m core.coverage --game bannerlord2        # 实机游玩后覆盖率审计
.\.venv\Scripts\python.exe -m games.bannerlord2.tools.import_skeleton # 全图定居点骨架/POI 增量导入
```

多源抽取流水线（三源多数表决 4-Pass）用法见 [knowledge/README.md](knowledge/README.md)。

## 验证

```powershell
.\.venv\Scripts\python.exe -m games.bannerlord2.adapter --source games/bannerlord2/fixtures/sample_campaign.json --once
.\.venv\Scripts\python.exe -m games.bannerlord2.adapter --source games/bannerlord2/fixtures/sample_battle.json --once
.\.venv\Scripts\python.exe -m unittest discover -s tests -v          # 全量单测（含 18 项 bannerlord2 专项）
.\.venv\Scripts\python.exe -m core.hud_overlay --self-test           # 主题自检（bannerlord2 换肤）
.\.venv\Scripts\python.exe -m examples.hud_overlay_reference --game bannerlord2 --self-test
```

## 验收状态与已知局限

- **已通过**：样例帧 Schema 校验、知识包防剧透门控/空间中性合规、全量单测（81 项，1 项环境跳过）。
- **待实机回归**：真实游戏进程中 SubModule 的直推链路、战场 4Hz 采样与围城态摘要、HUD 方位渲染。
- **已知良性提示**：沙盒游戏的全图阶段节点不绑定具体 zone（`preferred_zone_ids=null`），
  coverage 的 `zone_mismatch` 启发式可能对这类全局节点报出良性提示（详见 knowledge/README.md）。
