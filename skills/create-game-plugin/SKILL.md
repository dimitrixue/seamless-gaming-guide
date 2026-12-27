---
name: create-game-plugin
description: 通用社区插件制作、校验、打包与发布 Skill。指导 AI Agent 帮助社区作者为任意新单机游戏创建符合「引路人（YinLuRen）」零硬编码规范的插件（支持 Tier-1 纯数据 .ylr.zip 包与 Tier-2 开源遥测插件），按游戏品类路由模板并通过 tools/validate_plugin.py 确定性门禁。
---

# 引路人通用社区插件制作、打包与发布 Skill

## 核心设计原则（不可违背）
1. **核心层零硬编码**：所有改动必须严格限制在 `games/<game_id>/` 内，**严禁**修改 `core/` 或 `web_ui/` 来特判具体游戏。
2. **只读伴侣与安全底线**：仅面向单机玩法；严禁读写存档、修改游戏数值或绕过反作弊；联机/反作弊游戏只允许做 Tier-1 纯数据包或离线百科，禁止内存读取。
3. **诚实能力上报**：拿不到的遥测字段一律置 `null` 并把对应 `capabilities.*` 设为 `false`，绝不编造坐标或血量。
4. **严格防剧透分级**：每张攻略卡和剧情节点必须标注整数 `chapter >= 1`；L1（`direction`）绝不剧透 L2（`approach`）思路或 L3（`walkthrough`）详步。

## 第 1 步：确定分级（Tier-1 vs Tier-2）与品类模板

先向作者确认两件事：

### 1.1 选择插件信任分级
- **Tier-1 · 纯数据攻略包（`.ylr.zip`，推荐首选，1 小时出成品）**
  - **包含内容**：仅白名单数据文件（`manifest.json`、`ui_theme.json`、`knowledge/*.json`、`fixtures/demo_replay.json`、可选封面图与 `README.md`），**零可执行代码**。
  - **运行方式**：随行百科 + 本地防剧透三层指引 + 语音按需看图（`screen_capture: true`）。
  - **分发方式**：用 `tools/validate_plugin.py --pack-tier1` 打成带 SHA-256 清单的 `.ylr.zip`，可安全分享与导入。
- **Tier-2 · 完整遥测插件（含 `adapter.py` / Lua / C# / Unity Mod）**
  - **包含内容**：除 Tier-1 数据外，还含遥测适配器与开源游戏侧采集代码。
  - **分发方式**：通过 GitHub PR 提交**可读源码 + 构建脚本 + 游戏安装 Skill**，经社区审核与自动化 CI 门禁合并，**严禁**提交无法核验来源的闭源二进制 DLL/EXE。

### 1.2 加载对应游戏品类参考模板（必读其一）
根据目标游戏核心玩法，读取下列对应参考文件后再开始建目录：
- **线性章节 / 动作解谜**（如 RE4、黑神话、最后生还者）→ [references/genre-linear-chapter.md](references/genre-linear-chapter.md)
- **开放世界 / 多线任务沙盒**（如 GTA V、赛博朋克 2077、艾尔登法环）→ [references/genre-open-world.md](references/genre-open-world.md)
- **战略经营 / 模拟数值**（如 骑砍 2、星露谷、文明）→ [references/genre-strategy-sim.md](references/genre-strategy-sim.md)
- **纯画面零 Mod / 独立轻游**（如 空洞骑士、文字解谜、防作弊单机）→ [references/genre-screen-only.md](references/genre-screen-only.md)

## 第 2 步：创建标准插件目录脚手架

插件目录名与 `game_id` 必须完全一致（仅小写字母、数字、下划线，如 `black_myth_wukong`）：

```text
games/<game_id>/
├── manifest.json             # [必需] 元数据、进程名、坐标系、桌面展示、百科默认问题池
├── ui_theme.json             # [必需] 游戏专属 HUD 换肤配色、字体、圆角与动效
├── README.md                 # [必需] 支持版本、功能范围、安装/验收说明
├── knowledge/
│   ├── cards.json            # [必需] 三层防剧透攻略卡（每项含 chapter>=1, hints.direction/approach/walkthrough）
│   ├── story_graph.json      # [推荐] 章节/任务/阶段节点（同时供 HUD 进度匹配与随行百科检索）
│   ├── pois.json             # [推荐] 收集品/重要地点/商店/Boss 坐标或文字位置摘要
│   ├── config.json           # [可选] 物资别名、收集分类标签、区域分组除数
│   └── sources.json          # [推荐] 攻略参考来源与许可证说明（严禁整篇搬运版权原文）
├── fixtures/
│   ├── demo_replay.json      # [必需] 通过 schemas/telemetry.schema.json 校验的脱敏样例帧
│   ├── wiki_tips.json        # [可选] 随行百科离线高频术语速查
│   └── wiki_voices.json      # [可选] 四性格（warm_friend/tactical_coach/banter_buddy/concise_wiki）标杆语料
└── (仅 Tier-2)
    ├── adapter.py            # 继承 BaseGameAdapter，将原始快照映射为 TelemetryFrame v1.0
    ├── mod/ 或 lua/ 或 plugin/ # 开源游戏侧只读采集源码 + 构建脚本
    └── tools/                # 诊断/构建脚本
```

### 最小字段契约检查
- **`manifest.json`**：必须含 `game_id`、`display_name`、`engine`、`desktop`（`title`、`description`、`scene`、`questions` ≥ 6 条）、`capabilities`、`window_capture.process_names`（用于游戏进程检测与语音自动降音）。
- **`ui_theme.json`**：必须含 `theme_id`、`display_name` 与完整 9 色 `palette`（`background`、`surface`、`border`、`text_primary`、`text_muted`、`accent`、`warning`、`danger`、`safe`）。
- **`fixtures/demo_replay.json`**：必须通过 [schemas/telemetry.schema.json](../../schemas/telemetry.schema.json) 校验，且 `game_id` 一致、不含真实用户名或本机绝对路径。

## 第 3 步：构建高质量防剧透知识库

1. **三层梯度规范**：
   - `direction`（L1，15–35 字）：只指方向、观察点或准备提醒，**零谜底、零剧透**。
   - `approach`（L2，40–100 字）：讲清核心机制、破解思路或打法原则，保留玩家操作成就感。
   - `walkthrough`（L3，分步编号）：给出清晰可执行步骤与完成标志（同时会被桌面「随行百科」引用作详答参考）。
2. **规模目标**：不必盲目堆数量，先保证**高频卡关点 + 核心机制 + 易漏收集 + 常见避坑**覆盖到位（参考各品类模板推荐配比），并同步补齐 `story_graph.json` 与 `pois.json`（随行百科现已自动联动检索三表）。
3. **如有多源攻略网页**：可复用 [core/guide_ingestor.py](../../core/guide_ingestor.py) 管线进行多源交叉抽取与人工复核，禁止把未核对的自动草稿直接提交。

## 第 4 步：执行确定性校验与打包门禁（发布前必跑）

在仓库根目录依次执行以下全部命令，**任一项失败必须先修完再发布**：

```powershell
# 1. 插件结构、防剧透 chapter、Schema 与安全分级校验
python tools/validate_plugin.py games/<game_id>

# 2. 主题换肤与离线悬浮窗自检
python -m examples.hud_overlay_reference --game <game_id> --self-test

# 3. 零硬编码红线与全仓回归测试
python -m unittest tests.test_hud_and_hotkeys tests.test_desktop_app tests.test_validate_plugin

# 4. 打包 Tier-1 纯数据安全包 (.ylr.zip) 并复验 SHA-256 与零代码约束
python tools/validate_plugin.py games/<game_id> --pack-tier1 dist/<game_id>.ylr.zip
python tools/validate_plugin.py --verify-pack dist/<game_id>.ylr.zip
```

## 第 5 步：发布交付清单

### 发布 Tier-1 纯数据包（`.ylr.zip`）
- 附带 `dist/<game_id>.ylr.zip` 及 `--verify-pack` 通过截图/日志。
- 在发布帖注明：游戏版本、支持阶段（`chapter` 范围）、是否纯画面零 Mod、攻略卡/节点/POI 数量。

### 提交 Tier-2 完整遥测插件（GitHub PR）
1. 同步为该游戏编写一份玩家初始化配置 Skill：`skills/setup-<game_id>/SKILL.md`（参考 [skills/setup-re4-remake/SKILL.md](../setup-re4-remake/SKILL.md)）。
2. 附上至少 2 份不同场景的脱敏样例帧（如探索态 + 战斗/任务态）与 `tools/validate_plugin.py` 报告。
3. 严禁提交 `.env`、截图、本机 `.sqlite3` 观测库或未开源的闭源二进制文件。
