# 品类模板 1：线性章节 / 动作解谜类（Linear Chapter & Action-Adventure）

**典型代表**：《生化危机 4 重制版》《黑神话：悟空》《最后生还者》《死亡空间》《古墓丽影》

## 1. 进度轴与防剧透设计
- **`region.chapter`**：直接映射游戏原生章节号（整数 `1..N`，如 RE4 为 `1..16`）。
- **区域粒度**：每个章节拆分为核心房间/战斗场/谜题点作为 `story_graph.json` 节点，绑定 `zone_ids` 与 `objective_ids`。
- **L1/L2/L3 严控剧透**：谜题类卡片 L1 只能提示「检查哪面墙/哪件道具」，L2 给解法逻辑，L3 才给密码或机关顺序。

## 2. 知识库推荐配比（首版可用 → 完整精品）
- **`cards.json`**：首版 `40–80` 张（覆盖全流程核心 Boss、谜题、卡关遭遇战与强力武器获取）；完整版 `150–500` 张（可配合 `core/guide_ingestor.py` 批量采集）。
- **`story_graph.json`**：按章节顺序串联 `20–100` 个关键节点。
- **`pois.json`**：重点标注**错章不可回头（Missable）**的珍宝、收集品与关键武器，必填 `chapter` 与 `zone_id`。
- **`knowledge/config.json`**：配置 `collectible_kind_labels`（如珍宝/徽章/武器）与 `item_query_aliases`（方便玩家语音问「哪里有回血/装备」）。

## 3. 遥测与 HUD 设计建议（Tier-2）
- **优先采集字段**：`region.chapter`、`region.zone_id`、`objective.current_text`、`vitals.health_ratio`、`pose`（支持 3D 罗盘）、`extensions.weapons` / `inventory` / `collected_item_ids`。
- **已拾取去重**：将背包持有物品 ID 与同区实机掉落物配合上报，避免重复提示已拿过的武器或宝物。
- **HUD 风格建议**：暗色高对比战术卡片 + 顶部光条，战斗中默认 4px 左信号轨区分常规/高危/Boss 态；参考 [games/re4_remake/ui_theme.json](../../../games/re4_remake/ui_theme.json)。

## 4. 常见引擎采集路线（Tier-2 参考）
- **RE Engine**：REFramework Lua 写本地 JSON + `poll_adapter` 轮询（参考 `games/re4_remake/`）。
- **Unreal Engine 4/5**：UE4SS Lua 只读 Hook 写本地快照或直推 `POST /api/v1/telemetry`。
- **无合适 Mod 时**：先出 Tier-1 纯数据包 + `screen_capture: true` 上线。
