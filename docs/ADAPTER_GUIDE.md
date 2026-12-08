# 多游戏适配与接入指南 (`Adapter Guide`)

无论你负责哪一款游戏，都有两种方式接入「引路人」统一数据接入层：
- **方式 A（推荐，适合 C++ / C# 游戏内 Mod）**：直接在游戏进程或辅助线程内组装符合 [telemetry.schema.json](../schemas/telemetry.schema.json) 的 JSON，通过 `POST http://127.0.0.1:17890/api/v1/telemetry` 或 `WS ws://127.0.0.1:17890/ws/ingest` 推送。
- **方式 B（适合沙盒受限的脚本引擎，如 REFramework Lua）**：游戏内脚本将原始 JSON 写入沙盒允许的本地数据文件，由 `games/<game_id>/adapter.py` 继承 `BaseGameAdapter` 进行字段映射并推流到中心服务。

> **悬浮窗复用与参考示例**：接入统一服务后可直接启动公共悬浮窗 `python -m core.hud_overlay --game <game_id>`；如需了解悬浮窗全部交互机制、Win32/高 DPI 避坑或移植到其他前端栈，请阅读 [HUD_OVERLAY_GUIDE.md](HUD_OVERLAY_GUIDE.md) 并运行 [../examples/hud_overlay_reference.py](../examples/hud_overlay_reference.py)。

---

## 四款游戏接入映射对照表

| 标准字段 | `re4_remake` (REFramework) | `gta5` (ScriptHookV) | `bannerlord2` (C# SubModule) | `slime_rancher2` (Unity / VLM) |
| :--- | :--- | :--- | :--- | :--- |
| `session.mode` | `main` / `separate_ways` | `story` / `freeroam` / `mission` | `campaign_map` / `battle` / `settlement` | `exploration` / `conservatory` |
| `region.chapter` | `1~16` | 主线任务编号 / 阶段 | 天数 / 家族等级 / 战役阶段 | 游戏天数 |
| `region.zone_name` | `stage_name` / `map_scene` | 街区 / 区域名 (`ZONE`) | 城镇 / 村庄 / 战场区域 | 生物群系 (`Rainbow Fields` 等) |
| `pose.coord_system` | `y-up, right-handed` | `z-up, right-handed` | `z-up, right-handed` | `y-up, left-handed` |
| `vitals` | `health / max_health` | `Ped` 血量 + 护甲 (`extra.armor`) | 玩家/坐骑血量 (`extra.mount_hp`) | 体力 / 生命 (`extra.energy`) |
| `objective` | `PurposeManager` 中文目标 | 当前任务字幕 / 导航点 | 当前任务列表 / 围城目标 | 牧场图鉴 / 科技解锁目标 |
| `economy.currencies` | `ptas`, `spinels` | `cash`, `bank` | `denars`, `influence` | `newbucks` |
| `extensions` 典型内容 | 手提箱、武器、DA、蓝牌、人偶、悬赏 | 通缉星级、载具状态、暗杀股票表 | 部队编成、兵种伤亡、领地/外交态势 | 真空枪槽位、史莱姆种类、市场行情 |

---

## 最小可接入样例（纯画面降级游戏适用）

当某款游戏暂未开发内存插件时，只需上报最小合法帧，由 `screen_capture: true` 接管情境理解：

```json
{
  "schema_version": "1.0",
  "game_id": "slime_rancher2",
  "timestamp": "2026-11-27T14:30:00Z",
  "source": {
    "adapter": "screen_only_bridge",
    "transport": "http_push",
    "engine": "Unity (IL2CPP)"
  },
  "capabilities": {
    "position": false,
    "heading": false,
    "camera": false,
    "vitals": false,
    "objective": false,
    "region": false,
    "economy": false,
    "entities": false,
    "screen_capture": true
  },
  "session": {
    "mode": "exploration"
  }
}
```
