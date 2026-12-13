# 骑砍 2 知识包 (`games/bannerlord2/knowledge/`)

标准 6 件套 + 1 来源清单，全部通过 `FileKnowledgeEngine` 加载与防剧透门控验证。

| 文件 | 内容 |
| :--- | :--- |
| `config.json` | 游戏专属分类标签（商品/战马/藏身处/贵族兵征募村）、`zone_group_divisor=null`（沙盒地图无数字分区）、全图 **493 个官方中文地名**（`zone_names`，含战场场景 `battle_plain`） |
| `story_graph.json` | **16 个阶段节点**（chapter 1~6）：开局家族重建、招兵、战场指挥（`battle_active`）、围城攻坚（`siege_active`）、跑商工坊、打铁、竞技场、效忠封地、忠诚度防叛乱、自立建国、招募领主、龙旗主线、阴谋值、王国保卫战、攻城战术、统一收尾；沙盒/无主线任务由采集侧合成确定性目标 ID（`stage_1_rebuild`~`stage_6_conquest` / `battle_active` / `siege_active`）保证 0ms L1 稳定命中 |
| `cards.json` | **18 张战术/机制卡**：跑商差价、工坊选址、打铁订单、忠诚急救、总督匹配、贵族兵征募、王国政策、自立清单、婚姻同伴、阴谋管理、龙旗时机、攻城器械微操、攻城总攻、反弓骑圆阵、反重骑方阵、粮草士气、任务时限、同伴岗位 |
| `pois.json` | **492 个全图定居点 POI**（53 城镇 / 67 城堡 / 141 村庄 / 132 贵族兵征募村 / 99 藏身处，官方中文名 + 大地图坐标 + 村庄产出类型），全部统一挂 `zone_id=calradia_map` 与大地图帧对齐，由 `tools/import_skeleton.py --apply-safe` 从原生 XML 安全增量生成 |
| `enemies.json` | **17 条战场高危兵种/藏身处首领克制图鉴**（巴旦尼亚费奥纳冠军、库赛特可汗卫士、帝国精英具装骑兵、瓦兰迪亚方旗骑士、阿塞莱马穆鲁克重骑、斯特吉亚精锐亲卫、瓦兰迪亚狙击弩手、5 大藏身处首领等），`kind_names` 对齐 XML `NPCCharacter id` 与官方中文名，含 L1/L2/L3 梯度战术 |
| `sources.json` | 按阶段 1~6 组织 6 个来源组（3DM / 9game / 骑砍中文站 / Vaagame 主源 + GamerOfPassion / Blink5 英文核验源）共 25 个真实页面 + 14 组 `audit_keywords` |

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
真实主线任务 ID（`become_mercenary`、`kingdom_defense_war`、教程三连）已通过实机
`data/runtime/discovery/bannerlord2.json` 校验命中。
