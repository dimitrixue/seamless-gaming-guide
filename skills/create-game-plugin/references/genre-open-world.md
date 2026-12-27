# 品类模板 2：开放世界 / 多线任务沙盒类（Open World & Sandbox）

**典型代表**：《GTA V 故事模式》《赛博朋克 2077》《艾尔登法环》《塞尔达/类开放探索》《荒野大镖客 2》

## 1. 进度轴与防剧透设计
- **`region.chapter`**：将庞大主线归纳为 `5–8` 个大阶段（例如 GTA5 用 `1..6` 代表序章至结局阶段；法环可用「宁姆格福→利耶尼亚→王城→雪山→终局」映射为 `1..6`）。
- **任务与自由探索双态**：用 `session.mode` 清晰区分 `mission`（任务中，切任务简报/条件）与 `freeroam`（自由探索，切收集罗盘与随机事件提醒）。
- **防剧透原则**：大地图自由探索阶段，只释放 `poi.chapter <= current_chapter` 的收集点与区域机制，不提前剧透未抵达区域的 Boss 或终局任务。

## 2. 知识库推荐配比（重点：别只堆 `cards.json`！）
- **`story_graph.json`（核心主力）**：`60–250` 个主线/支线任务节点，结构化存放任务步骤、金牌/完美条件与路线分歧（随行百科现已直接检索 `story_graph.json`！）。
- **`pois.json`（核心主力）**：`100–300` 个大地图收集品、隐藏事件、商人或捷径坐标，标明 `chapter`、`category`、`summary`（包含屋顶/地下/洞口等高度提示）。
- **`cards.json`**：`40–100` 张高频系统机制、经济/配装/潜行/通缉避坑卡，不必把每个支线重复写进 `cards.json`。

## 3. 遥测与 HUD 设计建议（Tier-2）
- **坐标系核对**：开放世界常为 `Z-up`（如 RAGE / Unreal）或 `Y-up`（如 Unity / FromSoft），务必在 `manifest.json` 准确填写 `coord_system`（`up_axis`、`handedness`、`yaw_zero`），实机转身测试 3D 箭头旋转方向。
- **距离半径与过滤**：配置 `hud.static_collectible_radius`（如 `1800` 米）并接入 `collected_item_ids` 淘汰已完成点位；大地图暂停/打开地图界面时优雅静默，切回实机自动恢复。
- **热键避让**：游戏若占用 `Alt` 组合键，可在 `manifest.json` 的 `hud.hotkey_defaults` / `hotkey_aliases` 配置安全小键盘替代键。
- **参考实现**：[games/gta5/manifest.json](../../../games/gta5/manifest.json) 与 [games/gta5/README.md](../../../games/gta5/README.md)。

## 4. 安全硬红线
- 含联机模式的开放世界游戏（如 GTA Online、法环联机/EAC），**必须**在文档、Skill 与启动日志中强提醒「仅限离线单机模式使用，联机前务必移除 Mod」。
