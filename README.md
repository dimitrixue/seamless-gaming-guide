# 引路人 · Seamless Gaming Guide

面向单机剧情与策略游戏的 **AI 实时副驾统一基准框架**。在不打断游玩（少切屏、低剧透、风格化 HUD 融合）的前提下，结合**游戏实时遥测**、**按需屏幕感知（OCR / VLM）**、**结构化攻略知识库**与**语音/悬浮窗交互**，在玩家卡关或需要防漏提醒时给出「恰好够用」的下一步指引。

---

## 覆盖游戏与团队分工

| `game_id` | 游戏名称 | 引擎 | 接入路径 | 当前状态 |
| :--- | :--- | :--- | :--- | :--- |
| `re4_remake` | 生化危机 4 重制版 | RE Engine | REFramework Lua → HTTP Push | **完整参考实现（已实测跑通）** |
| `gta5` | Grand Theft Auto V | RAGE | ScriptHookV / SHVDN → HTTP/WS | 标准适配骨架 |
| `bannerlord2` | 骑马与砍杀 2：霸主 | TaleWorlds Engine | C# SubModule → HTTP/WS | 标准适配骨架 |
| `slime_rancher2` | 史莱姆农场 2 | Unity (IL2CPP) | MelonLoader → 本机 HTTP | [只读遥测与攻略浮窗原型](games/slime_rancher2/README.md) |

> 本仓库已用统一的**多游戏基准接入层**彻底替代早期的演示 Demo。所有组员与 AI 编码助手请先阅读 [AGENTS.md](AGENTS.md)。

---

## 目录结构

```text
seamless-gaming-guide/
├── AGENTS.md                   # 团队与 Agent 共同守则（必读）
├── requirements.txt            # Python 运行依赖
├── schemas/
│   └── telemetry.schema.json   # 统一遥测信封 JSON Schema (v1.0)
├── core/
│   ├── models.py               # Pydantic 数据契约、Schema 校验与通用方位计算
│   ├── adapter_base.py         # 游戏适配器抽象基类与 manifest 动态发现
│   ├── state_hub.py            # 多游戏实时状态中心、心跳监控与通用事件流
│   ├── interfaces.py           # 屏幕感知 / 知识库 / AI Agent / HUD 抽象协议
│   └── server.py               # aiohttp 统一接入服务 (HTTP + WebSocket)
├── games/
│   ├── re4_remake/             # 生化危机 4 重制版（完整参考实现 + Lua 脚本）
│   ├── gta5/                   # GTA V 接入骨架
│   ├── bannerlord2/            # 骑砍 2 接入骨架
│   └── slime_rancher2/         # 史莱姆农场 2 接入骨架
├── docs/
│   ├── ARCHITECTURE.md         # 统一接入层架构与数据流
│   └── ADAPTER_GUIDE.md        # 多引擎适配与直推接入指南
└── tests/
    └── test_unified_layer.py   # 端到端单元测试
```

---

## 快速启动

### 1. 安装依赖
```bash
pip install -r requirements.txt
```

### 2. 启动统一数据接入服务（默认 `http://127.0.0.1:17890`）
```bash
python -m core.server --host 127.0.0.1 --port 17890
```

### 3. 启动 RE4 重制版桥接器（以参考实现为例）
```bash
# 单次转换验证（不推送）
python -m games.re4_remake.adapter --source E:\RE\RE4\reframework\data\telemetry_state.json --once

# 持续推流到统一接入服务
python -m games.re4_remake.adapter --source E:\RE\RE4\reframework\data\telemetry_state.json --server http://127.0.0.1:17890 --interval 0.25
```

### 4. 查看实时状态与事件
- 健康检查：`GET http://127.0.0.1:17890/health`
- 已注册游戏与主题：`GET http://127.0.0.1:17890/api/v1/games`
- 当前活跃状态：`GET http://127.0.0.1:17890/api/v1/state`
- 最近事件流：`GET http://127.0.0.1:17890/api/v1/events`
- 实时订阅流：`WS ws://127.0.0.1:17890/ws/stream`

### 5. 运行单元测试
```bash
python -m unittest discover -s tests -v
```
