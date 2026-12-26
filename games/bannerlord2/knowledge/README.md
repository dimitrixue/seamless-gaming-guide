# 骑砍 2 知识包 (`games/bannerlord2/knowledge/`)

标准 6 件套 + 1 来源清单，全部通过 `FileKnowledgeEngine` 加载与防剧透门控验证。

| 文件 | 内容 |
| :--- | :--- |
| `config.json` | 游戏专属分类标签（商品/战马/藏身处/贵族兵征募村）、`zone_group_divisor=null`（沙盒地图无数字分区）、全图 **496 个官方中文地名**（`zone_names`，含战场场景 `battle_plain` 与三个合成区域 `calradia_map`=卡拉迪亚大地图 / `battle_zone`=战场 / `siege_zone`=围城营地，保证远离城镇时 HUD 不露英文 ID） |
| `story_graph.json` | **16 个阶段节点**（chapter 1~6）：开局家族重建、招兵、战场指挥（`battle_active`）、围城攻坚（`siege_active`）、跑商工坊、打铁、竞技场、效忠封地、忠诚度防叛乱、自立建国、招募领主、龙旗主线、阴谋值、王国保卫战、攻城战术、统一收尾；沙盒/无主线任务由采集侧合成确定性目标 ID（`stage_1_rebuild`~`stage_6_conquest` / `battle_active` / `siege_active`）保证 0ms L1 稳定命中；剧情模式主线已回填 **16 个原生 `QuestBase.StringId`**（教程三连 + 招募部队/寻找藏身处/遭遇掠袭者/营救家人/重建家族/与村民交谈/组装龙旗/龙旗碎片/会见导师/支持王国/削弱帝国/阴谋清剿/阴谋决战/统一帝国），旧夹具自造 ID（`become_mercenary`、`kingdom_defense_war`）已移除 |
| `cards.json` | **32 张战术/机制卡**：跑商差价速判、商队起步、工坊选址与利润链、战争期物价套利、忠诚日变化拆解、节庆与游戏、忠诚政策投票、断粮急救、驻军平衡、贵族兵征募、王国政策、自立清单、婚姻同伴、阴谋管理、龙旗时机、攻城器械微操、围城轰击节奏、攻城总攻、F2 指令树速查、弓弩停射齐射、反弓骑圆阵、反重骑方阵、对库赛特弓骑群战、对瓦兰迪亚重骑冲击、粮草士气、任务时限、同伴岗位等 |
| `pois.json` | **492 个全图定居点 POI**（53 城镇 / 67 城堡 / 141 村庄 / 132 贵族兵征募村 / 99 藏身处，官方中文名 + 大地图坐标 + 村庄产出类型），全部统一挂 `zone_id=calradia_map` 与大地图帧对齐，由 `tools/import_skeleton.py --apply-safe` 从原生 XML 安全增量生成 |
| `enemies.json` | **17 条战场高危兵种/藏身处首领克制图鉴**（巴旦尼亚费奥纳冠军、库赛特可汗卫士、帝国精英具装骑兵、瓦兰迪亚方旗骑士、阿塞莱马穆鲁克重骑、斯特吉亚精锐亲卫、瓦兰迪亚狙击弩手、5 大藏身处首领等），`kind_names` 对齐 XML `NPCCharacter id` 与官方中文名，含 L1/L2/L3 梯度战术 |
| `sources.json` | 按阶段 1~6 组织 6 个来源组共 **17 个去重页面**（跨章节重复 URL 已清理：blink5 / gamerofpassion / vaagame / 骑砍中文站 2112961 / 3DM 3804481_84 均只保留其最贴切章节一处）+ 14 组 `audit_keywords` |

## 来源与任务 ID 核验状态（2026-12-13 复审）

- **blink5.org 死链核验**：`https://blink5.org/mountandblade-bannor-lords-2/clan-tier-progression` 实测 **HTTP 200 存活**；路径中的 `bannor` 是该站点自身 slug（站点名即 "Mount & BladeBannerlord II Wiki"），**非本清单拼写错误**，故保留原样并在 `sources.json` 内注明。
- **`core.guide_ingestor` 实跑状态**：**未实跑**（需要 `.env` 中的 `DEEPSEEK_API_KEY`，本机未配置）。当前知识包为手工多源核验版本，`sources.json` 为人工维护；有 key 的机器可按下方命令增量补强。
- **任务 ID 标注纪律（红线）**：
  - `verified_by_discovery` 仅授予实机 `data/runtime/discovery/bannerlord2.json` 中**真实游玩帧**（数百帧、跨多小时）命中的 ID：教程三连（`travel_to_village_tutorial_quest` / `talk_to_the_headman_tutorial_quest` / `purchase_grain_tutorial_quest`）。
  - 旧夹具自造 ID `become_mercenary`、`kingdom_defense_war` 在 discovery 中仅 1 帧、时间戳与 fixtures 逐字节一致，且在本机 PC@v1.3.4 全量游戏 DLL 字节扫描中不存在，**已从 `import_skeleton.py` 目录与 `story_graph.json` 中移除，严禁标注 `verified_by_discovery`**。
  - `native_string_id` 表示真实存在于本机游戏二进制（StoryMode.dll UTF-16 字面量，字节级核验）的原生主线 ID，尚未经实机 discovery 帧回验。
- **剧情模式兜底**：C# / adapter 仅在 `current_id` 为空时才合成阶段目标 ID；真实主线 `QuestBase.StringId` 一律原样保留供 `core.discovery` 采集，剧情模式大地图因未收录主线 ID 而 `active_story_node=None` 的断链由上述原生主线 ID 回填解决。

## 防剧透与空间中性合规

- `region.chapter`（1~6）由 `games/bannerlord2/adapter.py` 与 C# SubModule 同构计算，`FileKnowledgeEngine` 按 `node.chapter <= current_chapter` 硬门控；
- 所有静态文案不含“左转/右转”等依赖朝向的相对方向词，实时方位由 `core/poi_matcher.py` 按 `pose.coord_system`（z-up / north_+y）动态渲染；
- `story_graph.json` 不含任何 `skel_`/TODO 骨架，未核验草稿只保留在 `data/runtime/skeleton/bannerlord2/`，绝不阻断 VLM `knowledge_gap` 兜底。

## 多源抽取流水线（需要 `.env` 中的 DEEPSEEK_API_KEY）

```powershell
# 试跑 1~2 个阶段并审阅冲突与梯度残留
.\.venv\Scripts\python.exe -m core.guide_ingestor --game bannerlord2 --chapters 1,2
# 查看 data/runtime/ingested/bannerlord2/ 下 ingestion_report.md 与 conflicts_review.json

# 全 1~6 阶段跑通后合入 story_graph.json / cards.json
.\.venv\Scripts\python.exe -m core.guide_ingestor --game bannerlord2 --chapters 1,2,3,4,5,6 --apply
```

> 当前知识包为手工多源核验版本（已通过全量单测与覆盖率审计）；抽取流水线可随时在有 key 的机器上增量补强。

## 覆盖率审计（实机游玩一轮后）

```powershell
.\.venv\Scripts\python.exe -m core.coverage --game bannerlord2
# 检查 data/runtime/discovery/coverage_bannerlord2.md
```

已知语义差异（非缺陷）：沙盒游戏的**全图阶段节点**不绑定具体 zone（`preferred_zone_ids=null`），
coverage 的 `zone_mismatch` 启发式可能对这类全局节点报出良性提示；战场/围城节点
（`bl2_battle_tactics` ↔ `battle_zone`、`bl2_siege_active` ↔ `siege_zone`）已按固定合成区域绑定验证通过；
教程三连主线任务 ID 已通过实机 `data/runtime/discovery/bannerlord2.json` 真实游玩帧校验命中，
其余原生主线 ID（重建家族/龙旗/阴谋等）为游戏二进制字面量核验，待实机回验。

### 2026-12-17 实机 coverage 结果（1142 真实帧）

- `unmapped_objectives = 0`：discovery 观察到的 3 个真实主线 ID（教程三连 + `locate_and_rescue_traveler_tutorial_quest`）全部命中 story 节点，**无断链**；
- `objective_issues = 6`：全部为 `zone_mismatch` 良性提示（全局阶段节点 `bl2_ch1_start` 不绑具体 zone，与上文已知语义一致）；
- `zone_issues = 1`：`village_ES3_2`（特维亚村庄场景）`uncovered_zone` 良性提示——村庄/城镇场景 zone_id 为定居点 StringId，无对应 story 节点属预期设计（场景内交互由卡片 + VLM 截图兜底）；
- `hostile_issues = 1`：`gated_mapping` 良性提示——大地图敌对条目 kind_id 是任务掠袭者**部队** StringId（`locate_and_rescue_traveller_quest_raider_party_*`），非兵种 NPCCharacter id，本就不进入 enemies.json 兵种图鉴。
