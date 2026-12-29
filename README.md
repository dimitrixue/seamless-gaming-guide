# 引路人 · Seamless Gaming Guide

面向单机剧情与策略游戏的 **AI 实时副驾统一基准框架**。在不打断游玩（少切屏、低剧透、风格化 HUD 融合）的前提下，结合**游戏实时遥测**、**按需屏幕感知（OCR / VLM）**、**结构化攻略知识库**与**语音/悬浮窗交互**，在玩家卡关或需要防漏提醒时给出「恰好够用」的下一步指引。

---

## 开源试玩快速上手（Windows 便携版）

[MIT License](LICENSE) · [贡献指南](CONTRIBUTING.md) · [安全政策](SECURITY.md) · [软件与社区路线图](docs/SOFTWARE_AND_COMMUNITY_ROADMAP.md)

1. 从 [GitHub Releases](https://github.com/dimitrixue/seamless-gaming-guide/releases) 下载 Windows 便携版 ZIP，完整解压后双击 `引路人.exe`。
2. **零 API Key 试玩**。打开「随行百科」（Wiki），选择游戏和当前进度，点击示例问题即可离线查询。
3. **自带模型（BYOM）**。打开「设置中心 → 模型与 API」，选择 OpenAI、Gemini 或 DeepSeek，核对服务地址和模型名，填入该服务的 API Key。使用本地 Ollama 时，先启动服务并选择已下载的模型，密钥可留空。测试连接成功后保存。

密钥以明文保存在本机 `.env` 中，请勿提交或随便携目录分享。

## 桌面客户端与四游戏巡演

双击 `dist/引路人/引路人.exe`，携带时复制整个 `dist/引路人/` 目录。根目录 `start_guide_unified.bat` 优先打开打包版，没有构建产物时使用项目 `.venv` 的 pythonw 启动源码版。直接运行源码可用 `python -m core.desktop_app`。桌面窗口使用 WebView2，透明悬浮窗由独立的 PyQt6 进程负责。关闭主窗口会退出本次启动的网关和悬浮窗。

首次打开可选择伙伴、配置模型与查看快捷键。「设置中心 → 新手教程」可以重开向导，也可用 `--show-onboarding`。无 Key 演示时，打开「随行百科」，选择游戏和进度，再点示例提问。开启防剧透时只取进度内的资料，未命中会提示资料不足。关闭保护后可查询全流程，再次开启会清空旧对话和推荐问题。样例包的问答来自各自的 `fixtures/wiki_tips.json`，不计入知识卡总量。

「定制引路人」保存后，下一次 AI 提问和 F1 对话使用新口吻。「设置中心 → 模型与 API」可测试和保存兼容接口，测试会向所选地址发送简短问候。保存的密钥以明文保存在本机 `.env`。分享目录前请移除个人 `.env` 和运行记录，保留离线语音模型。伙伴配置、语音设置、反馈分别保存在 `data/runtime/` 的 `companion.json`、`voice.json`、`feedback.jsonl`。社区卡片使用模拟数据，「体验安装」只加入本地愿望单，导入按钮提供 ZIP 包结构说明，暂未实现自动解压与安装。

点击卡片立即切换角落的常伴悬浮窗，点击「试试看指引」逐层展开 L1、L2、L3，「打开收集罗盘」显示附近物资（无数据时显示空状态）。巡演每 4 秒切换一次，点击停止或选择任一卡片可结束。卡片使用本地样例，遇到新的实机推帧自动停止巡演并切换游戏，实机仍需要对应插件或桥接器。多个来源并发时以最后收到的有效帧为准。

- 顶栏可切换常伴悬浮窗、OBS 录屏可见、语音陪玩。录制前打开 OBS 录屏可见，结束后关闭以恢复防自拍。
- Alt+G 逐层指引，Alt+H 收集，F1 按住提问，F2 收起并打断语音，F3 切换常显。
- 开发版通过 `.\tools\build_desktop_exe.ps1` 增量构建，保留 `dist\引路人` 里的个人配置。请勿直接分发此目录。
- 发行时先从托盘退出，再运行 `.\tools\build_desktop_exe.ps1 -CleanRelease`。脚本按 `packaging/desktop-assets.txt` 和冻结程序清单重建 `dist\引路人-release`，校验离线模型、文件内容与空凭据模板。新增公开资源要同步更新清单，替换模型要复核并更新 `tools/desktop_release.py` 中的四个摘要。
- 运行 `.\dist\引路人-release\引路人.exe --smoke-test` 后会产生本地自检记录。分发前运行 `.\build\desktop-env\Scripts\python.exe -X utf8 tools/desktop_release.py` 从同一冻结产物重新组装干净目录。使用者如需云服务，可在程序旁自行配置 `.env`。
- 保留终端模式 `python -m core.launcher --always-on` 和独立 HUD 模式 `python -m core.hud_overlay --auto-switch --always-on`。支持 `--include-in-capture`、`--no-voice`。启动器会复用本机兼容服务，退出时只关闭自己启动的服务。

如需显式向 17890 推送回放帧，可在服务就绪后运行以下任一命令。默认间隔 4 秒，手动模式按 Enter 继续。

```powershell
python -m examples.demo_four_games_switch
python -m examples.demo_four_games_switch --interval 8
python -m examples.demo_four_games_switch --manual
```

四份 `games/*/fixtures/demo_replay.json` 保留样例场景，清除原时间和私有扩展。RE4 来自本机 11 月 27 日实采帧，GTA V 来自 `d1c86d7` 的 legacy_active_mission，SR2 来自 `5436174` 的 sample_snapshot，骑砍 2 来自 `eab27f8` 的 sample_campaign。后两者用各自分支的适配器转换。队友样例未经独立实机核验。`demo_replay` 使用预写的三级文案，跳过 discovery 写入，不触发 Alt+G 云端生成，不能作为游戏策略或实机覆盖率证据。

实机策略可在各自 manifest 中声明 `"local_advisory": "advisory:build_local_advisory"`。对应模块提供无阻塞函数，接收 frame 和可选 query，返回 `core.advisory.LocalAdvisory` 的三层提示或 None。未配置、过期、异常时继续走原知识包流程。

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
│   ├── gta5/                   # GTA V 接入骨架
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
- `Alt+G`：立即显示本地 L1，后台请求 AI 定制三层指引。当前可见 L1 正文保持不变，切层时使用定制结果。无本地覆盖时显示加载提示。
- `Alt+H`：开/关左侧常亮动态全收集导航面板
- `F1`：按住语音提问、看图或纠偏，松开提交，再按打断当前回复（唯一主 AI 实时参谋，结合装备/弹药/点位/最近 Alt+G 指引作答）
- `F2`：打断语音并渐隐主提示，收集面板保持原状
- `F3`：切换常显。旧配置占用 F3 时保留原绑定，常显自动使用空闲组合键。

### 语音助手

按住 **F1** 说“我现在该怎么打”“帮我看看画面里这个图案”或“纠正一下，我已经到湖畔了”。按住时显示识别结果，松开后提交。再按即可打断，单次录音上限 30 秒。**F2** 立即取消语音并用 320 毫秒收起主提示，迟到的答案也保持隐藏。使用 **F3** 开启常显可恢复待命显示。

- 从托盘选择「语音助手」切换女声或男声，设置播报时游戏音量降低的百分比（默认 35%，0 关闭），开启按需看图或低生命值提醒。只有游戏进程对应的音频会话会降低音量。提醒默认关闭，开启后低生命值事件每分钟最多播报一次。
- 默认输入和播放设备取自 Windows。录音在本地用 CPU 流式识别，不保存、不上传。问题文字、最近两轮语音对话、必要的游戏状态和已解锁资料发往配置的模型服务。自动看图开启时，按需附带一帧前台游戏窗口图像，抓取失败、遥测失效时不附图。语音路径不保存截图，也不回退到桌面。切换章节、区域或目标后重置语音上下文。
- 常见的当前目标查询在本地回答。其他问题等待完整的结构化回答后显示文字，再将正文交给 [DeepSeek 语音合成](https://api-docs.deepseek.com/zh-cn/guides/tts/) 边接收边播放。云端服务可能产生费用。语音合成失败保留文字。托盘仍提供「文字提问 / 纠偏」与「手动看图」两个旧入口，语音设置仅作用于语音路径。
- 语音配置位于 `data/runtime/voice.json`，快捷键仍在 `data/runtime/hotkeys.json`。旧版自定义看图键和文字键分别迁移为语音和渐隐。服务复用 `/ws/voice`，仅接受本机桌面客户端。升级时请重启旧版统一服务和 HUD。

启动器会在 `data/runtime/hud.log` 中写入语音耗时。asr_done_ms、text_ready_ms、first_audio_write_ms 分别从松键算到识别完成、收到回答、首段音频写入设备。最后一项不含设备自身的播放延迟。

**首次在新电脑安装**，先安装 requirements.txt 中的依赖，再在项目根目录运行以下 PowerShell 命令。已安装模型的电脑可跳过下载。

```powershell
$name = "sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30"
$archive = "data/runtime/zipformer-zh.tar.bz2"
New-Item -ItemType Directory -Force data/runtime/voice | Out-Null
Invoke-WebRequest "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/$name.tar.bz2" -OutFile $archive
if ((Get-FileHash $archive).Hash -ne "5a2832047ea1f97dd0dc595b816c230c4bafad65cfc0341fa57517cadc50afd0") { throw "下载校验失败" }
tar -xf $archive -C data/runtime/voice --strip-components 1 "$name/encoder.int8.onnx" "$name/decoder.onnx" "$name/joiner.int8.onnx" "$name/tokens.txt"
tar -xf $archive -C data/runtime/voice --strip-components 2 "$name/test_wavs/0.wav"
python -m unittest tests.test_voice -v
```

### 3. 手动分步启动（开发调试）
```bash
# 启动统一数据接入与攻略服务（默认 http://127.0.0.1:17890）
python -m core.server --host 127.0.0.1 --port 17890

# 单次转换验证 RE4 遥测（不推送）
python -m games.re4_remake.adapter --source "<RE4_GAME_DIR>\reframework\data\telemetry_state.json" --once

# 持续推流到统一接入服务
python -m games.re4_remake.adapter --source "<RE4_GAME_DIR>\reframework\data\telemetry_state.json" --server http://127.0.0.1:17890 --interval 0.25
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
