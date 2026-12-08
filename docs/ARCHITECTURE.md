# 统一数据接入层架构 (`Architecture`)

## 1. 设计目标

对接四款底层技术栈迥异的游戏，核心原则是**「契约统一、实现解耦、能力诚实、渐进扩展」**：
- 游戏内 Mod / 插件只需关心如何从各自引擎安全取数，并将数据标准化为 `TelemetryFrame (v1.0)`。
- 统一服务 `StateHub` 与上层 AI / HUD / 语音模块**完全不感知游戏引擎差异**，只消费标准字段 + `capabilities` + `coord_system` + `ui_theme.json`。

---

## 2. 分层数据流

```mermaid
flowchart LR
    subgraph G["游戏侧适配器 (games/<game_id>/)"]
        G1["RE4 重制版\nREFramework Lua -> Bridge"]
        G2["GTA V\nScriptHookV -> HTTP/WS"]
        G3["骑马与砍杀 2\nC# SubModule -> HTTP/WS"]
        G4["史莱姆农场 2\nMod / 画面感知降级"]
    end

    subgraph I["统一接入层 (core/ + schemas/)"]
        VAL["Schema + Pydantic 双重校验\ntelemetry.schema.json (v1.0)"]
        HUB["StateHub\n最新状态 / 刷新率 / 通用事件流"]
        API["aiohttp 统一网关\nHTTP REST + WS /ws/ingest + /ws/stream"]
    end

    subgraph U["上层能力模块 (core/)"]
        VLM["按需屏幕感知\ncore/screen_capture.py + VLM"]
        RAG["防剧透知识与 3D 导航\ncore/knowledge.py + poi_matcher.py"]
        LLM["三层渐进攻略 Agent\ncore/guide_agent.py"]
        HUD["风格化无缝 HUD + 热键\ncore/hud_overlay.py + hotkeys.py"]
        PIPE["数据闭环与知识生产\ndiscovery / coverage / skeleton / guide_ingestor"]
    end

    G1 & G2 & G3 & G4 --> API
    API --> VAL --> HUB
    HUB -->|WS /ws/stream & REST| VLM & RAG & LLM & HUD & PIPE
    LLM -->|POST /api/v1/hud/hint| API
```

---

## 3. 核心接口清单 (`core/server.py`)

| 方法 & 路径 | 用途 | 消费方 |
| :--- | :--- | :--- |
| `GET /health` | 服务健康状态、各游戏在线状态与上报频率 (`hz`) | 主控台监控 (`WBS 3.2`) |
| `GET /api/v1/games` | 动态扫描 `games/*` 返回全部 `manifest.json` 与 `ui_theme.json` | 客户端 / HUD 换肤 |
| `GET /api/v1/schema` | 下发 `schemas/telemetry.schema.json` | 各语言插件自检 |
| `POST /api/v1/telemetry` | 接收并校验单帧 `TelemetryFrame`，更新 `StateHub` 并广播 | 桥接器 / C++ / C# Mod |
| `WS /ws/ingest` | 高频持久化遥测推流入口 | C++ / C# Mod |
| `GET /api/v1/state` | 获取当前活跃游戏（及全游戏概览）最新标准状态 | AI Agent / 调试工具 |
| `GET /api/v1/state/{game_id}` | 获取指定游戏最新标准状态 | 调试工具 |
| `GET /api/v1/events` | 拉取通用语义事件（进战/脱战/换区/目标变更/低血量） | AI Agent 触发器 |
| `POST /api/v1/hud/hint` | 下发 HUD 提示（含 `hint_level` 与 `direction_deg`）到订阅端 | AI Agent / 测试工具 |
| `POST /api/v1/guide/progressive` | 生成/缓存当前情境的三层渐进攻略 Bundle（L1/L2/L3） | HUD / CLI 客户端 |
| `POST /api/v1/guide/ask` | 处理玩家自由提问、主动看图分析与口述状态纠偏 | HUD / CLI 客户端 |
| `GET /api/v1/discovery/{game_id}` | 查询实机游玩累积发现的未知目标/地名/精英记录 | 覆盖率分析 / 调试工具 |
| `WS /ws/stream` | 实时广播 `telemetry`、`event`、`hud_hint` 消息 | 无缝 HUD / 客户端 |

---

## 4. 坐标系与方向箭头约定

为避免各游戏坐标轴混淆，`pose.coord_system` 强制显式声明：
- **RE4 重制版 (`re4_remake`)**：`up_axis="y"`, `handedness="right"`, `unit="meter"`, `yaw_zero="north_+z"`
- **GTA V (`gta5`)**：`up_axis="z"`, `handedness="right"`, `unit="meter"`, `yaw_zero="north_+y"`
- **骑马与砍杀 2 (`bannerlord2`)**：`up_axis="z"`, `handedness="right"`, `unit="meter"`, `yaw_zero="north_+y"`
- **史莱姆农场 2 (`slime_rancher2`)**：`up_axis="y"`, `handedness="left"`, `unit="meter"`, `yaw_zero="north_+z"`

上层方向计算通过 `core.models.compute_relative_bearing_deg()` 读取 `coord_system` 统一换算为相对视角偏转角 `[-180, +180]`。

---

## 5. 悬浮窗与热键复用说明

- 各游戏推荐直接复用 `python -m core.hud_overlay --server http://127.0.0.1:17890 --game <game_id>`。
- 完整的 Win32 透明穿透、`WDA_EXCLUDEFROMCAPTURE` 防自拍、高 DPI 贴合、热键降级轮询、0ms L1 防跳屏状态机与双浮窗联动规范见 [HUD_OVERLAY_GUIDE.md](HUD_OVERLAY_GUIDE.md)，零游戏依赖可运行示例见 [../examples/hud_overlay_reference.py](../examples/hud_overlay_reference.py)。
