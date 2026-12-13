# 引路人 · Seamless Gaming Guide

面向单机剧情与策略游戏的 **AI 实时副驾统一基准框架**。在不打断游玩（少切屏、低剧透、风格化 HUD 融合）的前提下，结合**游戏实时遥测**、**按需屏幕感知（OCR / VLM）**、**结构化攻略知识库**与**语音/悬浮窗交互**，在玩家卡关或需要防漏提醒时给出「恰好够用」的下一步指引。

---

## 覆盖游戏与团队分工

| `game_id` | 游戏名称 | 引擎 | 接入路径 | 当前状态 |
| :--- | :--- | :--- | :--- | :--- |
| `re4_remake` | 生化危机 4 重制版 | RE Engine | REFramework Lua → HTTP Push | **完整参考实现（全 16 章知识包 + 实机跑通）** |
| `gta5` | Grand Theft Auto V | RAGE | ScriptHookV / SHVDN → HTTP/WS | 标准适配骨架 |
| `bannerlord2` | 骑马与砍杀 2：霸主 | TaleWorlds Engine | C# SubModule → HTTP/WS | 标准适配骨架 |
| `slime_rancher2` | 史莱姆农场 2 | Unity (IL2CPP) | MelonLoader/BepInEx 或纯画面降级 | 标准适配骨架 |

> 本仓库已用统一的**多游戏基准接入层**彻底替代早期的演示 Demo。所有组员与 AI 编码助手请先阅读 [AGENTS.md](AGENTS.md)，最新开发进展与工程经验复盘见 [docs/DEV_EXPERIENCE_AND_PROGRESS.md](docs/DEV_EXPERIENCE_AND_PROGRESS.md)。

---

## 目录结构

```text
seamless-gaming-guide/
├── AGENTS.md                   # 团队与 Agent 共同守则（必读）
├── .env.example                # 模型 API 与推理参数配置模板
├── requirements.txt            # Python 运行依赖
├── start_re4_guide.bat         # Windows 一键启动 RE4 实时引导栈
├── schemas/
│   └── telemetry.schema.json   # 统一遥测信封 JSON Schema (v1.0)
├── core/
│   ├── models.py               # Pydantic 数据契约、Schema 校验与通用方位计算
│   ├── adapter_base.py         # 游戏适配器抽象基类与 manifest 动态发现
│   ├── state_hub.py            # 多游戏实时状态中心、心跳监控与通用事件流
│   ├── interfaces.py           # 屏幕感知 / 知识库 / AI Agent / HUD 抽象协议
│   ├── poi_matcher.py          # 游戏无关 3D 空间锚点、收集/物资导航与行内实时方位渲染
│   ├── knowledge.py            # 章节门控防剧透知识检索与精英/Boss 战术图鉴引擎
│   ├── llm_client.py           # OpenAI 兼容多模态 LLM/VLM 客户端
│   ├── screen_capture.py       # 按需单帧游戏窗口截屏服务
│   ├── guide_agent.py          # 三层渐进式攻略 Agent（支持玩家纠偏与按需看图）
│   ├── guide_cli.py            # 交互式 CLI 调试客户端
│   ├── hotkeys.py              # Win32 全局热键与三层渐进状态机（含冲突降级轮询）
│   ├── hud_overlay.py          # PyQt6 主题自适应透明穿透 HUD、全收集导航与托盘设置
│   ├── discovery.py            # 实机遥测自动发现记录器（跨会话累积未知 ID/地名/精英）
│   ├── coverage.py             # 知识库覆盖率审计与待审 stub 草稿生成器
│   ├── skeleton.py             # 离线游戏目录骨架与地标 POI 增量构建器
│   ├── guide_ingestor.py       # 三源多数表决 4-Pass 攻略抽取、自动 ID 对齐与梯度修复流水线
│   └── server.py               # aiohttp 统一接入与攻略服务 (HTTP + WebSocket)
├── games/
│   ├── re4_remake/             # 生化危机 4 重制版（完整参考实现 + Lua + 全 16 章知识包 + 工具）
│   ├── gta5/                   # GTA V 故事模式适配器
│   ├── bannerlord2/            # 骑砍 2 接入骨架
│   └── slime_rancher2/         # 史莱姆农场 2 接入骨架
├── docs/
│   ├── ARCHITECTURE.md         # 统一接入层架构与数据流
│   ├── ADAPTER_GUIDE.md        # 多引擎适配与直推接入指南
│   ├── HUD_OVERLAY_GUIDE.md    # 悬浮窗架构、Win32 避坑与功能实现参考指南（必读）
│   └── DEV_EXPERIENCE_AND_PROGRESS.md # 项目进展总览与工程开发经验总结
├── examples/
│   ├── README.md               # 零游戏依赖悬浮窗参考示例说明
│   └── hud_overlay_reference.py # 可运行 HUD + 模拟遥测/三层渐进交互完整示例
└── tests/
    ├── test_unified_layer.py
    ├── test_knowledge_and_poi.py
    ├── test_guide_agent_and_vlm.py
    ├── test_hud_and_hotkeys.py
    ├── test_discovery_coverage.py
    ├── test_skeleton_builder.py
    └── test_guide_ingestor.py
```

---

## 快速启动

### 1. 安装依赖与环境配置
```bash
pip install -r requirements.txt
cp .env.example .env
# 在 .env 中填入 DEEPSEEK_API_KEY / DEEPSEEK_BASE_URL / DEEPSEEK_MODEL
```

### 2. 一键启动 RE4 重制版实时引导栈（推荐）
```bash
# Windows 直接运行（自动拉起统一服务 + RE4 遥测桥接 + 风格化 HUD + CLI）
start_re4_guide.bat

# 或通过 Python 模块启动（支持 --no-hud / --screen-mode auto|always|never）
python -m games.re4_remake.tools.launch_live_guide
```

默认 HUD 全局热键（可在系统托盘「热键设置...」自定义并持久化）：
- `Alt+G`：唤醒 HUD 并秒出本地 L1 方向指引，后台异步生成/精修 L1→L2→L3（已显示时继续按可瞬时切换 L1/L2/L3）
- `Alt+H`：开/关左侧常亮动态全收集导航面板
- `F8`：强制单帧截屏分析当前画面（VLM）
- `F9`：唤出悬浮提问 / 玩家纠偏输入框，窗口内按 `F2` 可用中文语音输入
- `F10`：显示 / 隐藏 HUD 悬浮窗

#### 可选的离线中文语音输入

首次部署时，在项目根目录用启动 HUD 的同一个 Python 运行 `python -m core.voice_model`。该命令从 PyPI 安装 sherpa-onnx 并从 [官方发布页](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models) 下载约 166 MB 的 SenseVoice 模型压缩包，校验后放入 `data/runtime/voice-pack/`。此目录不随 Git 同步。已安装的电脑可离线听写，无需语音 API 密钥。

1. 按 `F9` 打开提问窗。默认输入问题，也可以先点下方的纠偏框。
2. 按 `F2` 或点「中文语音」，看到「录音中」后说普通话。说完再按 `F2` 或点「停止录音」，每次最多 20 秒。
3. 文字会插入光标处或替换选中的内容。可以修改或继续听写，按 `Enter` 才提交。按 `Esc` 关闭窗口会取消本次录音或识别。

识别使用系统默认麦克风，音频只在本机内存中处理。提交时沿用原有提问和截屏选项。若没有声音，请在 Windows「设置 → 系统 → 声音 → 输入」检查默认麦克风，并在「隐私和安全性 → 麦克风」允许桌面应用访问。语音不可用时仍可打字。

### 3. 手动分步启动（开发调试）
```bash
# 启动统一数据接入与攻略服务（默认 http://127.0.0.1:17890）
python -m core.server --host 127.0.0.1 --port 17890

# 单次转换验证 RE4 遥测（不推送）
python -m games.re4_remake.adapter --source E:\RE\RE4\reframework\data\telemetry_state.json --once

# 持续推流到统一接入服务
python -m games.re4_remake.adapter --source E:\RE\RE4\reframework\data\telemetry_state.json --server http://127.0.0.1:17890 --interval 0.25
```

### 4. 查看实时状态与接口
- 健康检查：`GET http://127.0.0.1:17890/health`
- 已注册游戏与主题：`GET http://127.0.0.1:17890/api/v1/games`
- 当前活跃状态：`GET http://127.0.0.1:17890/api/v1/state`
- 最近事件流：`GET http://127.0.0.1:17890/api/v1/events`
- 实时订阅流：`WS ws://127.0.0.1:17890/ws/stream`
- 渐进式攻略：`POST http://127.0.0.1:17890/api/v1/guide/progressive` / `POST /api/v1/guide/ask`

### 5. 运行单元测试、HUD 主题自检与悬浮窗参考示例
```bash
python -m unittest discover -s tests -v
python -m core.hud_overlay --self-test

# 零游戏依赖交互式悬浮窗示例（可体验 0ms L1→L2→L3、防跳屏、动态罗盘、Alt+H 收集面板）
python -m examples.hud_overlay_reference --game re4_remake
python -m examples.hud_overlay_reference --self-test
```

---

## 知识库覆盖率（自动发现）

正常启动实时引导（`core.server`）并游玩游戏时，服务端会自动将实机观察到的目标编号、区域、敌人 `kind_name` 与关键交互物跨会话累积记录到 `data/runtime/discovery/<game>.json`（可通过 `GET /api/v1/discovery/<game>` 查看，或启动时传 `--no-discovery` 关闭）。

游玩结束后可离线运行覆盖率分析工具生成报告与补全草稿：

```bash
python -m core.coverage --game re4_remake
```

将在 `data/runtime/discovery/` 下生成 `coverage_<game>.md`、`coverage_<game>.json` 与 `coverage_<game>_stubs.json`，包含以下检查项：
- `objective_issues`：命中了错误节点（`no_node` / `objective_not_bound` / `zone_mismatch`）。
- `unmapped_objectives`：知识包尚未绑定的剧情目标，附带 `StoryNode` stub 草稿。
- `zone_issues`：缺少中文地名的 `unnamed_zone` 或无节点/卡片/POI 覆盖的 `uncovered_zone`。
- `hostile_issues`：高血量未收录精英（`unmapped_elite`）或被章节/区域门控挡住的映射（`gated_mapping`）。
- `missing_pois`：关键武器/推进道具周围缺少静态 POI，附带 `PoiEntry` 草稿。
- `correction_hotspots`：结合 `data/runtime/corrections.jsonl` 统计的玩家高频纠偏热点。

> 生成的 `stub` 仅为待审核草稿，**不会自动修改知识包**；确认内容无误后再人工或通过后续流水线并入对应游戏知识库。

---

## 离线知识库骨架构建（全章目录与地标导出）

无需手打游戏即可先构建全章 ID 骨架与地标坐标库（以 RE4 为例，从游戏导出的 `re4_catalog.json` 与 `warp.csv` 离线导入）：

```bash
# 生成全 16 章骨架草稿到 data/runtime/skeleton/re4_remake/
python -m games.re4_remake.tools.import_skeleton

# 加上 --apply-safe 会安全地仅向 config.json 补充缺失中文地名、向 pois.json 追加去重地标
python -m games.re4_remake.tools.import_skeleton --apply-safe
```

输出目录 `data/runtime/skeleton/re4_remake/` 包含：
- `catalog_index.json`：按章节归类的目标/区域/地标与全量道具、敌人、悬赏字典（供后续攻略抽取与 ID 自动对齐消费）。
- `story_nodes_skeleton.json`：未覆盖章节的 `StoryNode` 骨架草稿（仅作运行时草稿，**不会**直接写入 `story_graph.json`，避免阻塞未完善章节的 VLM 看图触发）。
- `zone_names_new.json`、`pois_new.json`、`skeleton_report.md`。

---

## 三源多数表决 4-Pass 攻略抽取与自动对齐（全 1–16 章）

基于离线生成的 `catalog_index.json` 与 `games/<game>/knowledge/sources.json`（游民星空 + 3DM + PowerPyx 三源交叉核对），通过 4-Pass 穷举抽取、zone-scoped 节点拆分与 L1/L2/L3 梯度多样性修复，可自动构建结构化 `StoryNode` / `KnowledgeCard` 并完成真实 `objective_id`、`zone_id`、`poi_id` 对齐（RE4 全 16 章已合并产出 99 节点 / 543 卡片，0 冲突、0 梯度残留）：

```bash
# 试跑指定章节（仅生成草稿与对比报告到 data/runtime/ingested/<game>/，不改动正式知识包）
python -m core.guide_ingestor --game re4_remake --chapters 1,2,3

# 人工审阅 ingestion_report.md、comparison_existing_vs_ingested.md 与 conflicts_review.json 无误后合入
python -m core.guide_ingestor --game re4_remake --chapters 1,2,3 --apply
```

输出产物包括 `story_nodes_draft.json`、`cards_draft.json`、`conflicts_review.json`、`ingestion_report.md` 与 `comparison_existing_vs_ingested.md`。
