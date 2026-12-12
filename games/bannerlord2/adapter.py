from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Any

import aiohttp

from core.adapter_base import BaseGameAdapter
from core.models import (
    Capabilities,
    CoordSystem,
    EconomyState,
    EntitiesState,
    EntityEntry,
    MetaInfo,
    ObjectiveState,
    Pose,
    RegionState,
    SessionState,
    SourceInfo,
    TelemetryFrame,
    Vec3,
    VitalsState,
    validate_telemetry_dict,
)


BANNERLORD_COORD_SYSTEM = CoordSystem(
    up_axis="z",
    handedness="right",
    unit="meter",
    yaw_zero="north_+y",
)

# 战役/家族发展阶段 1~6 的中文名（对应 region.chapter，与 knowledge 防剧透门控对齐）
STAGE_NAMES_ZH: dict[int, str] = {
    1: "开局流民与家族重建",
    2: "雇佣兵与经济起飞",
    3: "效忠封臣与领地运营",
    4: "自立建国与外交扩张",
    5: "龙旗主线与阴谋决战",
    6: "攻城略地与统一卡拉迪亚",
}

# extensions 扁平化契约中「必须保持浅字典（≤8 个标量、不含 name 键）」的字段
_FLAT_DICT_FIELDS = ("fief_alert", "siege_state", "battle_summary", "trade_tip", "party_composition")
# extensions 命名列表字段（元素形如 {"name": "..."}，≤12 项）
_NAMED_LIST_FIELDS = ("troop_roster", "active_wars", "active_quests", "companion_radar", "nearby_hostile_names")

_BATTLE_MODES = ("battle", "siege")
_VALID_MODES = ("campaign_map", "battle", "siege", "settlement", "main_menu")


def _vec3(data: Any) -> Vec3 | None:
    if not isinstance(data, dict):
        return None
    x, y, z = data.get("x"), data.get("y"), data.get("z")
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (x, y, z)):
        return Vec3(x=float(x), y=float(y), z=float(z))
    return None


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _as_int(value: Any) -> int | None:
    num = _as_number(value)
    return int(num) if num is not None else None


def derive_campaign_stage(clan_tier: Any, dragon_banner_delivered: Any, conspiracy_active: Any) -> int:
    """将家族等级 + 龙旗/阴谋进度映射为整数战役阶段 1~6（region.chapter）。

    - 1: 0 级家族（开局流民与家族重建）
    - 2: 1~2 级家族（雇佣兵与经济起飞）
    - 3: 3 级家族（效忠封臣与领地运营）
    - 4: 4 级家族（自立建国与外交扩张）
    - 5: 已递交龙旗 / 阴谋任务激活（龙旗主线与阴谋决战）
    - 6: 5~6 级家族（攻城略地与统一卡拉迪亚）
    """
    tier = _as_int(clan_tier)
    delivered = bool(dragon_banner_delivered)
    conspiracy = bool(conspiracy_active)
    if tier is None:
        return 1
    if tier <= 0:
        return 1
    if tier <= 2:
        return 2
    if tier == 3:
        return 3
    if tier == 4:
        return 5 if (delivered or conspiracy) else 4
    return 6


def _norm_named_list(raw: Any, render: Any) -> list[dict[str, str]]:
    """把结构化列表规范为 extensions 契约要求的 `[{"name": ...}, ...]`（≤12 项）。

    render 为可调用对象（entry dict -> 显示字符串），用于把 count / days_left 等
    结构化字段折叠进 name 字符串，保证 `_summarize_extensions()` 能直接提取。
    """
    if not isinstance(raw, list):
        return []
    items: list[dict[str, str]] = []
    for entry in raw[:12]:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        try:
            rendered = str(render(entry)).strip()
        except Exception:
            rendered = name.strip()
        if rendered:
            items.append({"name": rendered})
    return items


def _render_troop(entry: dict[str, Any]) -> str:
    name = str(entry.get("name") or "").strip()
    count = entry.get("count")
    return f"{name} x{int(count)}" if isinstance(count, (int, float)) and not isinstance(count, bool) else name


def _render_quest(entry: dict[str, Any]) -> str:
    name = str(entry.get("name") or "").strip()
    days = entry.get("days_left")
    return (
        f"{name}(剩{int(days)}天)"
        if isinstance(days, (int, float)) and not isinstance(days, bool)
        else name
    )


def _render_identity(entry: dict[str, Any]) -> str:
    return str(entry.get("name") or "").strip()


class Bannerlord2Adapter(BaseGameAdapter):
    """Mount & Blade II: Bannerlord raw-snapshot -> TelemetryFrame v1.0 mapper.

    Way A (recommended): the C# SubModule pushes standard TelemetryFrame JSON directly
    to POST /api/v1/telemetry; this adapter is not needed then.
    Way B (debug/file bridge): the SubModule (or any export tool) writes the raw snapshot
    below to telemetry_state.json and this adapter polls + transforms + pushes it.

    Raw snapshot shape (see games/bannerlord2/README.md for the full contract):
    {
      "timestamp": "2026-12-12T06:00:00Z",
      "transport": "file_bridge",
      "mode": "campaign_map" | "battle" | "siege" | "settlement" | "main_menu",
      "campaign": { clan_tier, campaign_day, season_day, campaign_stage, denars,
                    influence, party_size, party_limit, party_morale, food_days,
                    daily_gold_change, conspiracy_strength, dragon_banner_delivered,
                    conspiracy_active, party_wounded_ratio, party_composition },
      "position": {x, y, z}, "heading_yaw_deg": 123.4,
      "health": 91.0, "max_health": 100.0, "mount_hp": 85.0, "mount_max_hp": 100.0,
      "quest": { current_id, current_text, sub_objectives: [{id, text, days_left}] },
      "active_quests": [{id, name, days_left}],
      "settlement": {id, name, kind}, "scene": {id, name, is_siege},
      "troop_roster": [{id, name, count}],
      "nearby_hostiles": [{id, name, kind, position, distance, size, health}],
      "allies": [{id, name, kind, position, distance, size}],
      "nearby_interactables": [{id, name, kind, position, distance}],
      "active_wars": [{name, strength_ratio}],
      "fief_alert": {...}, "siege_state": {...}, "battle_summary": {...},
      "trade_tip": {...}, "companion_radar": [{name}],
      "error": null
    }
    """

    game_id = "bannerlord2"

    def __init__(self, source_path: Path | None = None) -> None:
        self.source_path = source_path

    def read_raw(self) -> dict[str, Any] | None:
        if self.source_path is None or not self.source_path.is_file():
            return None
        for attempt in range(3):
            try:
                with self.source_path.open("r", encoding="utf-8") as handle:
                    return json.load(handle)
            except json.JSONDecodeError:
                if attempt == 2:
                    raise
                time.sleep(0.02)
        return None

    def _source_age_sec(self) -> float | None:
        if self.source_path is None or not self.source_path.is_file():
            return None
        return round(max(0.0, time.time() - self.source_path.stat().st_mtime), 3)

    def transform(self, raw: dict[str, Any]) -> TelemetryFrame:
        campaign = raw.get("campaign") if isinstance(raw.get("campaign"), dict) else {}
        quest_raw = raw.get("quest") if isinstance(raw.get("quest"), dict) else {}
        settlement_raw = raw.get("settlement") if isinstance(raw.get("settlement"), dict) else {}
        scene_raw = raw.get("scene") if isinstance(raw.get("scene"), dict) else {}

        def camp_get(key: str) -> Any:
            """campaign 嵌套字段优先，兼容旧版顶层平铺快照。"""
            if campaign.get(key) is not None:
                return campaign.get(key)
            return raw.get(key)

        mode = raw.get("mode") if raw.get("mode") in _VALID_MODES else "campaign_map"
        pos = _vec3(raw.get("position"))
        if pos is not None and mode == "campaign_map":
            # 大地图只有 2D 位置（Position2D），z 固定为 0，不做编造
            pos = Vec3(x=pos.x, y=pos.y, z=0.0)

        heading = raw.get("heading_yaw_deg")
        heading = float(heading) if isinstance(heading, (int, float)) and not isinstance(heading, bool) else None

        health = _as_number(raw.get("health"))
        max_health = _as_number(raw.get("max_health"))
        mount_hp = _as_number(raw.get("mount_hp"))
        mount_max_hp = _as_number(raw.get("mount_max_hp"))
        ratio = round(health / max_health, 4) if health is not None and max_health and max_health > 0 else None
        extra: dict[str, Any] | None = None
        if mount_hp is not None or mount_max_hp is not None:
            extra = {}
            if mount_hp is not None:
                extra["mount_hp"] = mount_hp
            if mount_max_hp is not None:
                extra["mount_max_hp"] = mount_max_hp

        # region.chapter：优先取插件算好的 campaign_stage（1~6），否则由家族等级+龙旗进度推导
        stage = _as_int(camp_get("campaign_stage"))
        if stage is None or stage < 1 or stage > 6:
            stage = derive_campaign_stage(
                camp_get("clan_tier"),
                camp_get("dragon_banner_delivered"),
                camp_get("conspiracy_active"),
            )

        zone_id = settlement_raw.get("id") or scene_raw.get("id")
        zone_name = settlement_raw.get("name") or scene_raw.get("name") or raw.get("settlement_name")
        sub_zone = None
        map_id = None
        if scene_raw.get("id"):
            map_id = scene_raw.get("id")

        currencies: dict[str, float] = {}
        if camp_get("denars") is not None and _as_number(camp_get("denars")) is not None:
            currencies["denars"] = _as_number(camp_get("denars"))
        if camp_get("influence") is not None and _as_number(camp_get("influence")) is not None:
            currencies["influence"] = _as_number(camp_get("influence"))

        hostiles: list[EntityEntry] = []
        for enemy in raw.get("nearby_hostiles") or []:
            if not isinstance(enemy, dict):
                continue
            hostiles.append(
                EntityEntry(
                    id=enemy.get("id"),
                    name=enemy.get("name"),
                    kind=enemy.get("kind") or "hostile",
                    position=_vec3(enemy.get("position")),
                    distance=enemy.get("distance"),
                    health=enemy.get("health"),
                    max_health=enemy.get("max_health"),
                    status=enemy.get("status"),
                )
            )

        allies: list[EntityEntry] = []
        for ally in raw.get("allies") or []:
            if not isinstance(ally, dict):
                continue
            allies.append(
                EntityEntry(
                    id=ally.get("id"),
                    name=ally.get("name"),
                    kind=ally.get("kind") or "ally",
                    position=_vec3(ally.get("position")),
                    distance=ally.get("distance"),
                    status=ally.get("status"),
                )
            )

        interactables: list[EntityEntry] = []
        for item in raw.get("nearby_interactables") or []:
            if not isinstance(item, dict):
                continue
            interactables.append(
                EntityEntry(
                    id=item.get("id"),
                    name=item.get("name"),
                    kind=item.get("kind") or "interactable",
                    position=_vec3(item.get("position")),
                    distance=item.get("distance"),
                )
            )

        # objective：主线/当前任务 + 活跃任务子目标（附剩余天数）
        sub_objectives: list[dict[str, Any]] | None = None
        quest_subs = quest_raw.get("sub_objectives")
        if isinstance(quest_subs, list) and quest_subs:
            sub_objectives = [
                {
                    "id": sub.get("id"),
                    "text": sub.get("text"),
                    "days_left": sub.get("days_left"),
                }
                for sub in quest_subs
                if isinstance(sub, dict)
            ]
        if sub_objectives is None and isinstance(raw.get("active_quests"), list):
            sub_objectives = [
                {
                    "id": q.get("id"),
                    "text": q.get("name"),
                    "days_left": q.get("days_left"),
                }
                for q in raw["active_quests"][:6]
                if isinstance(q, dict)
            ]
        current_id = quest_raw.get("current_id") or raw.get("main_story_id")
        current_text = quest_raw.get("current_text") or raw.get("main_story_text")

        # extensions：严格执行扁平化契约（标量透传 / ≤8 标量浅字典 / ≤12 项 {"name":...} 列表）
        extensions: dict[str, Any] = {}
        for key in (
            "campaign_day",
            "clan_tier",
            "season_day",
            "party_size",
            "party_limit",
            "party_morale",
            "food_days",
            "daily_gold_change",
            "conspiracy_strength",
            "party_wounded_ratio",
        ):
            val = _as_number(camp_get(key))
            if val is not None:
                extensions[key] = val
        extensions["campaign_stage"] = stage

        for field in _FLAT_DICT_FIELDS:
            data = raw.get(field)
            if not isinstance(data, dict):
                continue
            compact = {
                k: v
                for k, v in list(data.items())[:8]
                if k != "name" and isinstance(v, (str, int, float, bool))
            }
            if compact:
                extensions[field] = compact

        troop_roster = _norm_named_list(raw.get("troop_roster"), _render_troop)
        if troop_roster:
            extensions["troop_roster"] = troop_roster
        active_wars = _norm_named_list(raw.get("active_wars"), _render_identity)
        if active_wars:
            extensions["active_wars"] = active_wars
        active_quests = _norm_named_list(raw.get("active_quests"), _render_quest)
        if active_quests:
            extensions["active_quests"] = active_quests
        companion_radar = _norm_named_list(raw.get("companion_radar"), _render_identity)
        if companion_radar:
            extensions["companion_radar"] = companion_radar

        frame_dict: dict[str, Any] = {
            "schema_version": "1.0",
            "game_id": self.game_id,
            "timestamp": raw.get("timestamp") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": SourceInfo(
                adapter="bannerlord_submodule",
                transport=raw.get("transport") or "file_bridge",
                engine="TaleWorlds Engine",
            ).model_dump(mode="json"),
            "capabilities": Capabilities(
                position=pos is not None,
                heading=heading is not None,
                camera=False,
                vitals=health is not None,
                objective=bool(current_id or current_text or sub_objectives),
                region=zone_id is not None or zone_name is not None,
                economy=bool(currencies),
                entities=bool(hostiles or allies or interactables),
                screen_capture=True,
            ).model_dump(mode="json"),
            "session": SessionState(
                mode=mode,
                in_combat=mode in _BATTLE_MODES or None,
                in_menu=mode == "main_menu" or None,
                paused=mode == "main_menu" or None,
            ).model_dump(mode="json"),
            "region": RegionState(
                chapter=stage,
                chapter_name=STAGE_NAMES_ZH.get(stage),
                zone_id=zone_id,
                zone_name=zone_name,
                sub_zone=sub_zone,
                map_id=map_id,
            ).model_dump(mode="json"),
            "pose": Pose(
                position=pos,
                heading_yaw_deg=heading,
                coord_system=BANNERLORD_COORD_SYSTEM,
            ).model_dump(mode="json"),
            "vitals": VitalsState(
                health=health,
                max_health=max_health,
                health_ratio=ratio,
                extra=extra,
            ).model_dump(mode="json"),
            "objective": ObjectiveState(
                current_id=current_id,
                current_text=current_text,
                sub_objectives=sub_objectives,
            ).model_dump(mode="json"),
            "economy": EconomyState(currencies=currencies or None).model_dump(mode="json"),
            "entities": EntitiesState(
                nearby_hostiles=hostiles or None,
                allies=allies or None,
                nearby_interactables=interactables or None,
            ).model_dump(mode="json"),
            "extensions": extensions,
            "meta": MetaInfo(
                error=raw.get("error"),
                source_age_sec=self._source_age_sec(),
            ).model_dump(mode="json"),
        }
        return validate_telemetry_dict(frame_dict)


async def _push_loop(source: Path, server_url: str, interval: float) -> None:
    adapter = Bannerlord2Adapter(source_path=source)
    endpoint = server_url.rstrip("/") + "/api/v1/telemetry"

    async with aiohttp.ClientSession() as session:
        last_timestamp: str | None = None
        while True:
            try:
                raw = adapter.read_raw()
                if raw is not None:
                    ts = raw.get("timestamp")
                    if ts != last_timestamp:
                        frame = adapter.transform(raw)
                        async with session.post(endpoint, json=frame.model_dump(mode="json")) as resp:
                            if resp.status >= 400:
                                text = await resp.text()
                                print(f"[bannerlord2_bridge] push failed ({resp.status}): {text}")
                            else:
                                last_timestamp = ts
            except (json.JSONDecodeError, OSError):
                pass
            except Exception as exc:
                print(f"[bannerlord2_bridge] error: {exc}")
            await asyncio.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Mount & Blade II: Bannerlord telemetry bridge (file-bridge mode)")
    parser.add_argument(
        "--source",
        type=Path,
        default=None,
        help="Path to SubModule debug dump telemetry_state.json (default: data/runtime/bannerlord2_telemetry_state.json)",
    )
    parser.add_argument("--server", default="http://127.0.0.1:17890", help="Unified server base URL")
    parser.add_argument("--interval", type=float, default=0.5, help="Polling interval in seconds")
    parser.add_argument("--once", action="store_true", help="Transform one frame and print to stdout")
    args = parser.parse_args()

    source = args.source
    if source is None:
        source = Path(__file__).resolve().parents[3] / "data" / "runtime" / "bannerlord2_telemetry_state.json"

    if args.once:
        adapter = Bannerlord2Adapter(source_path=source)
        raw = adapter.read_raw()
        if raw is None:
            raise FileNotFoundError(f"Telemetry source not found: {source}")
        frame = adapter.transform(raw)
        print(json.dumps(frame.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return

    asyncio.run(_push_loop(source, args.server, args.interval))


if __name__ == "__main__":
    main()
