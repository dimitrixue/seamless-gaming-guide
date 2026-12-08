# AGENTS.md — 「引路人」团队与 Agent 共同守则

本文档是所有开发人员、游戏适配器作者及 AI Agent（编码助手 / 运行时攻略 Agent）必须共同遵守的最高工程与产品规范。

---

## 一、工程解耦铁律（编码 Agent 与开发者必读）

我们同时适配 **生化危机 4 重制版（RE Engine / Lua）**、**GTA V（RAGE / C++ 或 C#）**、**骑马与砍杀 2（TaleWorlds / C#）**、**史莱姆农场 2（Unity IL2CPP / C# 或纯画面降级）**。四款游戏引擎、内存结构、坐标系、输入方式完全异构，因此：

1. **核心层零硬编码**
   - 严禁在 `schemas/`、`core/` 或公共客户端代码中出现任何特定游戏的 ID、字段名、章节名、币种名或 `if game_id == "..."` 分支。
   - 公共核心层只认识 [schemas/telemetry.schema.json](schemas/telemetry.schema.json) 定义的标准信封。
   - 游戏发现必须通过扫描 `games/*/manifest.json` 动态完成，禁止在核心代码维护硬编码游戏注册表。

2. **游戏专属逻辑严格收敛**
   - 每款游戏的采集脚本、字段转换适配器、视觉主题（`ui_theme.json`）、本地词典、知识库与专属文档，必须全部收敛在 `games/<game_id>/` 目录内。
   - 所有游戏特有但无法归入标准核心字段的数据（如 RE4 的手提箱/DA 动态难度、GTA V 的通缉星级/载具/暗杀股票、骑砍 2 的部队士气/家族影响/领地态势、史莱姆农场 2 的牧场栅栏/市场波动），**一律放入 `extensions` 对象中透传**，不得污染标准顶层 Schema。

3. **诚实声明能力矩阵 (`capabilities`)**
   - 每个适配器必须在 `manifest.json` 和每帧遥测的 `capabilities` 中如实声明支持哪些维度（`position`、`heading`、`camera`、`vitals`、`objective`、`region`、`economy`、`entities`、`screen_capture`）。
   - 拿不到或暂未接入的字段必须设为 `null` 或省略，并将对应能力标记为 `false`。**绝不允许编造默认值伪装成真实数据**。
   - 当某些维度不可用时（如某些游戏只能截屏识别、无内存接口），上层通过 `screen_capture`（VLM/OCR）与玩家输入补充情境。

4. **显式声明三维坐标系 (`pose.coord_system`)**
   - 不同引擎的坐标轴方向完全不同（如 RE Engine 为 Y-up 右手系，RAGE / TaleWorlds 为 Z-up，Unity 为 Y-up 左手系）。
   - 上报 `pose` 时必须附带 `coord_system`（`up_axis`、`handedness`、`unit`、`yaw_zero`），方向箭头与地图投影计算一律读取该元数据，严禁隐式假设。

5. **游戏进程与调试安全守则**
   - **只读优先**：遥测插件不得篡改游戏存档、金钱、任务旗标或玩家属性。
   - **性能节流与容错**：高频数据（坐标/血量）与低频数据（掉落物/任务/文档）分层采集；禁止每帧全量扫表或无节流刷盘；所有反射/内存调用必须做异常保护，禁止在游戏日志中高频刷错。
   - **脏数据与幽灵实体治理**：游戏内存常残留未卸载的搭档（如全零坐标、超远距离实体）或跨区对象，适配器与匹配层必须按 `zone_group`、坐标有效性及距离阈值过滤，严禁将脏数据透传给上层 Agent。
   - **内部 ID 以实机遥测与导出字典为准**：敌人 `kind_name`、主线 `objective_id`、区域 `zone_id` 不得凭记忆猜测，必须通过游戏内目录导出（`core/skeleton.py`）与实机发现（`core/discovery.py` + `core/coverage.py`）校验命中。
   - **仓库与游戏目录解耦**：游戏安装目录内只部署/同步运行时必需的最小插件文件，工程源码、测试与知识库全部保留在本仓库。

6. **标准与语言无关接入**
   - 任何语言编写的 Mod（C++ ASI、C# SubModule、Lua 脚本、Python 桥接器）只要向本地统一服务推送符合 `telemetry.schema.json` 的 JSON（`POST /api/v1/telemetry` 或 `WS /ws/ingest`），即视为合规接入。

7. **知识库生产与空间中性守则（攻略抽取 / 知识编辑必读）**
   - **空间方位中性铁律**：静态知识库（`StoryNode` / `KnowledgeCard`）中**严禁**写死依赖玩家朝向的相对方向词（如「左转」「右转」「左手边」「正前方」「身后」）；必须以建筑物、地标锚点或门牌相对关系描述位置。实时相对方位一律交由 `core/poi_matcher.py` 结合 `pose + camera + coord_system` 动态渲染。
   - **长目标按区拆分（Zone-Scoped Splitting）**：当单个 `objective_id` 横跨多个大区或场景阶段（如战后搜刮与下一区域推进共用同一目标编号）时，必须拆分为多个带 `preferred_zone_ids` 的独立 `StoryNode`，防止跨区误命中与错误引导。
   - **严禁将未核验骨架直接写入正式库**：`story_nodes_skeleton.json` 等占位草稿只能保留在 `data/runtime/skeleton/`，**禁止**直接合入 `story_graph.json`，以免造成「假命中」从而阻断运行时 VLM `knowledge_gap` 自动看图兜底。
   - **多源交叉核验与梯度门禁**：批量构建知识包应采用「游戏导出目录骨架 + 多源攻略多数表决抽取（`core/guide_ingestor.py`） + 覆盖率审计（`core/coverage.py`）」流水线；合并前必须确保 L1/L2/L3 梯度防剧透检测残留为 `0` 且无未处理冲突。
   - **武器与物资语义分层**：物品与补给提示必须区分常规枪械、近战武器（如小刀类）与特殊/一次性重武器，不得混排优先级或误报低价值补给。

---

## 二、运行时攻略 Agent 共同守则（对齐项目精益画布）

1. **零非预期剧透**
   - 只依据玩家当前 `region`、`objective`、已触发状态及明确提问的范围作答。
   - 未经玩家主动要求，**禁止**提前透露后续章节剧情、未到达区域的隐藏机制或剧透式 Boss 反转。

2. **三层渐进式展开**
   - `direction`（默认 · L1 方向提示）：只给出大方向、搜索区域或检查点，保留探索乐趣。
   - `approach`（L2 方法思路）：玩家追问“怎么做/打不过”时，给出机制解法、弱点思路或配装建议。
   - `walkthrough`（L3 详细步骤与来源）：玩家明确卡住请求保姆级步骤时，才给出精确步骤、坐标指引及攻略来源。

3. **多源融合与玩家纠偏优先**
   - 优先使用低延迟、零幻觉的后台结构化遥测；仅在信息缺失或涉及纯画面谜题时，按需触发单帧截屏（VLM/OCR）。
   - 当玩家口述纠正当前地点、任务或状态时，**无条件以玩家纠偏覆盖当前上下文判断**，并记录纠偏反馈用于持续优化。

4. **多游戏无缝 UI 适配与低延迟体验原则**
   - **优先复用公共悬浮窗**：任何接入统一服务的游戏，推荐直接复用 `python -m core.hud_overlay --game <game_id>`，只需配置 `manifest.json`（含 `window_capture`）与 `ui_theme.json`。若需在异构技术栈（Electron/C#/C++）自研或移植悬浮窗，**必须严格对齐 [docs/HUD_OVERLAY_GUIDE.md](docs/HUD_OVERLAY_GUIDE.md) 与可运行示例 [examples/hud_overlay_reference.py](examples/hud_overlay_reference.py)** 的全部机制。
   - HUD 悬浮窗与交互面板通过读取 `games/<game_id>/ui_theme.json` 动态切换配色、字体层级、边框风格与提示动效，确保提示样式与当前游戏原生 UI 风格深度融合。
   - 运行时保持置顶、透明、鼠标穿透，不抢占游戏键盘鼠标焦点；同时启用 `WDA_EXCLUDEFROMCAPTURE` 防止 VLM 截屏把 HUD 自身拍入造成幻觉循环，提问弹窗关闭后须立即归还游戏前景焦点（`SetForegroundWindow`）。
   - **L1 秒出与防跳屏**：热键唤醒 HUD 时须优先秒出本地确定性 L1，后台单次 LLM 调用异步生成 L1/L2/L3 结构化 Bundle；若 Bundle 就绪时玩家正在阅读当前可见 L1，须静默缓存而不强行覆写界面，避免阅读跳屏，在下次切换 L2/L3 时无缝呈现。
   - **热键冲突平滑降级**：全局热键注册失败（如 Windows `RegisterHotKey` 返回 `winerr=1409`）时，须自动降级为轮询边沿触发（`fallback_polling`），不得静默失效或中断启动。

---

## 三、新增或修改游戏适配器 / 知识包的提交检查清单

- [ ] `games/<game_id>/manifest.json` 完整填写 `game_id`、`display_name`、`engine`、`coord_system`、`capabilities`。
- [ ] `games/<game_id>/ui_theme.json` 定义主色、强调色、背景透明度、警告色与字体风格 Token。
- [ ] 适配器的输入/输出已提供至少 1 份真实或脱敏样例帧并通过 `schemas/telemetry.schema.json` 校验。
- [ ] 知识库文本无依赖朝向的相对方向硬编码，跨区长目标已通过 `preferred_zone_ids` 拆分，未将空骨架直接写入 `story_graph.json`。
- [ ] 多源攻略抽取产物已通过 L1/L2/L3 梯度门禁与冲突审核（`conflicts_review` 与梯度残留问题均已清零）。
- [ ] 运行 `python -m unittest discover -s tests -v` 全部通过且无新增硬编码跨游戏分支。
