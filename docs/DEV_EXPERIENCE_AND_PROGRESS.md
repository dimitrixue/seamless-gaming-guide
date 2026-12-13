# 项目进展与开发经验总结 (`Dev Experience & Progress`)

> 更新时间：2026-12-13 | 对应主干基线：RE4 重制版全 16 章知识库合入 + 骑砍 2 C# SubModule 完整接入（全图知识包）+ 骑砍 2 评审整改（P0/P1 修复）阶段

---

## 一、阶段性进展总览

### 1. 架构与核心通用层（`core/` · 100% 游戏无关）
- **统一遥测契约与网关**：完成 `schemas/telemetry.schema.json (v1.0)`、`core/models.py`、`core/adapter_base.py`、`core/state_hub.py`、`core/server.py`（HTTP REST + `WS /ws/ingest` + `WS /ws/stream`），支持动态扫描 `games/*/manifest.json` 与异构三维坐标系（Y-up 右手/左手、Z-up 右手）相对方位换算。
- **3D 空间导航与防剧透知识引擎**：
  - `core/poi_matcher.py`：实现同区（`zone_group`）掉落物/收集品过滤、3D 实时相对方位渲染、武器/近战/重武器补给分层排序。
  - `core/knowledge.py`：实现章节门控防剧透检索、基于 `objective_id + preferred_zone_ids` 的区域感知 `StoryNode` 匹配，以及精英/Boss 战术图鉴匹配。
- **三层渐进攻略 Agent + 按需 VLM**：
  - `core/guide_agent.py` + `core/llm_client.py` + `core/screen_capture.py`：单次结构化 Bundle 请求输出 L1/L2/L3，支持玩家口述纠偏覆盖上下文、按需单帧窗口截屏（VLM）以及 `knowledge_gap` 自动看图兜底。
- **风格化无缝 HUD 与全局热键**：
  - `core/hud_overlay.py` + `core/hotkeys.py`：PyQt6 透明置顶鼠标穿透悬浮窗，读取 `ui_theme.json` 动态换肤；支持左侧动态全收集导航面板、3 秒倒计时淡出、系统托盘自定义热键持久化与 Win32 热键冲突自动降级。
- **数据闭环与知识库生产流水线**：
  - `core/discovery.py` + `core/coverage.py`：实机游玩跨会话自动记录未知目标/区域/敌人/交互物，离线输出 `coverage_<game>.md` 与待审核 `stubs.json`。
  - `core/skeleton.py`：离线导入游戏导出目录与地标坐标，构建全章 ID 骨架与安全增量（地名 + 去重 POI）。
  - `core/guide_ingestor.py`：升级至 **三源多数表决 + 4-Pass 穷举抽取 + 梯度多样性修复（Diversity Repair）+ 新旧知识库并排对比报告** 流水线。

### 2. 四款游戏适配进度

| 游戏 (`game_id`) | 当前状态 | 关键指标 / 产物 |
| :--- | :--- | :--- |
| `re4_remake` | **全链路跑通（参考实现）** | REFramework Lua 实时遥测 + 全 16 章正式知识包（**99** StoryNodes / **543** KnowledgeCards / **171** 3D POIs / **15** 精英图鉴 / **136** 中文地名）；60 个目录主线目标 100% 对齐，三源冲突 **0**，L1/L2/L3 梯度残留 **0** |
| `gta5` | 标准适配骨架就绪 | `manifest.json`、`ui_theme.json`、`adapter.py`、Schema 校验单测通过 |
| `bannerlord2` | **C# SubModule 完整接入 + 评审整改（P0/P1 已修复，待实机回归）** | SubModule 直推 + 文件桥接双通道；6+1 知识包（**16** 阶段节点 / **18** 战术卡 / **492** POI / **493** 中文地名 / **17** 兵种图鉴 / **25** 来源）；免 VS 构建部署工具；**22 项专项单测通过**；修复队列生命周期、配置映射、落盘断链、v1.0 透传、POI 全图过滤、跑商 isSelling/库存、合成目标 ID 等 20+ 项评审问题 |
| `slime_rancher2` | 标准适配骨架就绪 | `manifest.json`、`ui_theme.json`、`adapter.py`（支持纯画面降级）、Schema 校验单测通过 |

### 3. 自动化测试保障
- `tests/` 共 8 个测试模块（`test_unified_layer`、`test_knowledge_and_poi`、`test_guide_agent_and_vlm`、`test_hud_and_hotkeys`、`test_discovery_coverage`、`test_skeleton_builder`、`test_guide_ingestor`、`test_bannerlord2_pack`），**81 项单元测试全部通过**（1 项 RE4 目录环境跳过，耗时约 7.5s）。

---

## 二、核心开发经验与踩坑复盘

### 经验 1：静态知识严禁写死相对方向，实时方位必须由引擎坐标系动态算
- **踩坑现象**：早期攻略卡片与 LLM 抽取结果频繁出现「进门左转」「右手边梯子」「正前方木屋」等描述，玩家转身或从反方向进入区域时完全失效甚至误导。
- **工程解法**：
  1. 在 `core/guide_ingestor.py` 与 `core/guide_agent.py` 中强制约束**空间方位中性原则**，只保留基于建筑物、门牌、火堆、风车等固定地标锚点的描述。
  2. 实时「左前方 12m / 右后方 6m」完全由 `core/poi_matcher.py` 依据每帧 `pose + camera + coord_system` 实时计算渲染。

### 经验 2：单 `objective_id` 跨多区时必须按 `zone_id` 拆分 StoryNode
- **踩坑现象**：RE4 中多个主线目标编号横跨大片区域（如第 1 章 `1105` 覆盖村庄广场战后搜刮、农场与湖畔聚落；第 2 章 `1202` 覆盖废弃工厂、溪谷与村长宅；第 6 章关隘与村长战前段），若 1 个 `objective_id` 只对应 1 条大节点，玩家在农场或战后广场会收到错误阶段的提示。
- **工程解法**：引入 `preferred_zone_ids` 区域感知匹配与 `guide_ingestor` 的 zone-scoped StoryNode 自动拆分机制，结合当前 `region.zone_id` 精准命中子阶段节点。

### 经验 3：大规模知识库必须走「离线目录骨架 + 多源多数表决 + 梯度门禁」流水线
- **演进路径**：手工逐章编写（成本高、易漏收集品）→ 离线导出游戏目录骨架（`re4_catalog.json` + `warp.csv`）→ 中英双源自动对齐 → **游民星空 + 3DM + PowerPyx 三源多数表决 + 4-Pass 穷举卡片抽取 + 梯度多样性修复**。
- **关键收获**：
  - 单源攻略普遍存在漏项（如漏发条人偶、漏小钥匙或漏珍宝），三源交叉比对可将全 16 章收集/解谜/战术/悬赏/陷阱覆盖率拉满至 543 张卡片且实现 0 实质冲突。
  - 4-Pass 中的梯度修复门禁有效拦截了「L1 剧透具体步骤」或「L1/L2/L3 文本雷同」问题，全 16 章初检发现的 5 处梯度问题均被自动修复至 0 残留。
  - 引入新旧知识库并排对比报告（`comparison_existing_vs_ingested.md`）与 Option B 合并策略，既保全了手工精调的关键节点（如第 1 章战后村庄搜刮），又平滑合入了全 16 章三源增量。

### 经验 4：绝不能把未核验的空骨架直接写入 `story_graph.json`
- **踩坑风险**：离线导出全章目标后，如果直接把没有正文/策略的空 `StoryNode` 写进正式 `story_graph.json`，运行时会因为「命中了节点」而不再触发 `knowledge_gap`，进而**阻断 VLM 自动截屏兜底**。
- **工程解法**：`core/skeleton.py` 强制将骨架草稿隔离在 `data/runtime/skeleton/`，`--apply-safe` 只允许安全增量写入中文地名（`config.json`）与去重 3D POI（`pois.json`）。

### 经验 5：HUD 交互的「0ms 秒出 + 后台静默缓存防跳屏 + 热键降级」
- **踩坑现象**：
  1. 若按热键后同步等待 LLM 返回，3~5 秒黑窗/转圈会严重打断战斗节奏。
  2. 若先显示本地 L1，等 3 秒后后台 LLM 返回又强行刷新当前 L1 文本，玩家读到一半会突然跳屏。
  3. Windows 上部分全局热键（如 `Alt+G`）可能被显卡驱动或录屏软件抢占导致 `RegisterHotKey` 报 `winerr=1409`。
- **工程解法**：
  - 按热键立刻 0ms 显示本地确定性 L1，后台单次 LLM 请求生成完整 L1/L2/L3 Bundle。
  - Bundle 就绪时若用户正在阅读当前可见 L1，仅静默写入缓存不覆盖画面，待用户下次按热键切 L2/L3 时无缝切换。
  - `core/hotkeys.py` 检测到 `winerr=1409` 时自动回退到 `fallback_polling` 边沿检测，保证任意环境下热键可用。

### 经验 6：游戏内存遥测的脏数据与内部 ID 陷阱
- **踩坑现象**：
  - RE4 中未出场搭档在内存中会以全零坐标或超远距离「幽灵实体」形态出现，导致 Agent 误以为搭档在场。
  - 同地图不同子区的掉落物容易串区干扰当前导航。
  - 村长 Mendez 与电锯村民 Salvador 的内部 `kind_name` 曾因经验推断错误导致精英战术卡未命中。
  - 菜刀/格斗刀与特殊重武器若与常规枪械混在一起，会导致推荐武器与弹药提示错乱。
- **工程解法**：在适配器与 `poi_matcher` 层实施幽灵搭档过滤、`zone_group` 强隔离、近战/重武器优先级分层；通过 `core/discovery.py` + `core/coverage.py` 在实机游玩时自动捕获真实 ID 并输出缺失报告。

---

## 三、后续工作建议

1. **RE4 实机全章回归与纠偏闭环**：基于全 16 章知识包推进实机测试，持续收集 `data/runtime/discovery/re4_remake.json` 与 `corrections.jsonl`，按需微调局部 POI 坐标与精英触发阈值。
2. **向其余两款游戏复制流水线**：`gta5`、`slime_rancher2` 接入各自遥测/截屏数据源后，可直接复用 `core/skeleton.py`、`core/guide_ingestor.py`、`core/coverage.py` 快速构建知识包，无需改动 `core/`；`bannerlord2` 已按此路径完成接入（C# SubModule + 全图知识包），下一步为实机回归。
3. **语音交互与主控台完善**：在现有 `core/guide_agent.py` 与 `core/server.py` 接口之上接入轻量 ASR/TTS 与统一主控台监控面板。
