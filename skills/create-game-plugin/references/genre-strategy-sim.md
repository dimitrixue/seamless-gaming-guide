# 品类模板 3：战略经营 / 模拟数值类（Strategy, RPG Management & Simulation）

**典型代表**：《骑马与砍杀 2：霸主》《星露谷物语》《文明》《戴森球计划》《缺氧》《全面战争》

## 1. 进度轴与防剧透设计
- **`region.chapter`**：**切勿**直接把「游戏天数」当作 `chapter`！应将发展里程碑映射为 `1..6` 整数阶段（如骑砍 2 按家族等级 `0→6` 与龙旗状态映射到 `1..6`；星露谷可按「首年春夏→社区中心→沙漠/姜岛→完美度」映射为 `1..5`），实际天数放 `extensions.campaign_day`。
- **多模式切换**：利用 `session.mode` 区分宏观层（如 `campaign_map` / `farm` / `settlement`）与战术层（如 `battle` / `siege` / `mine`），不同模式下节流频率不同（大地图 `1 Hz`，战场 `4 Hz`）。

## 2. 知识库推荐配比
- **`cards.json`（核心主力）**：`50–120` 张高密度机制卡、流派/兵种克制卡、经济/配方/节气卡、常见破产/崩盘避坑卡（这类玩家最爱在桌面「随行百科」查深度策略！）。
- **`pois.json`（图鉴/地图主力）**：`50–500` 个城镇、村落、资源产地、特产/招募点（如骑砍 2 的 492 个定居点，随行百科可直接查「瓦拉戈斯堡卖什么/招什么兵」）。
- **`story_graph.json`**：`6–20` 个阶段发展目标节点，不硬绑具体坐标（`preferred_zone_ids: null`）。

## 3. 遥测 `extensions` 扁平化契约（Tier-2 必读）
为确保 `core/guide_agent.py` 高效提取态势，严禁在 `extensions` 里塞深层嵌套大数组：
- **核心标量**：`campaign_day`、阶段、资金净流入、粮食/体力天数、关键预警值。
- **浅层状态字典（≤8 字段）**：如 `fief_alert`、`trade_tip`、`battle_summary`、`siege_state`。
- **精简命名列表（≤12 项）**：每项用 `{"name": "..."}` 浓缩（如兵种编成、当前交战方、临期任务）。
- **HUD 风格建议**：使用 `flat_panel: true` + 温润羊皮纸/木质/浅色调与 4px 左侧动态信号轨区分和平/缺粮/交战状态；参考 [games/bannerlord2/ui_theme.json](../../../games/bannerlord2/ui_theme.json)。
