from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import tempfile
import time
from typing import Any
from uuid import uuid4

import aiohttp

from core.adapter_base import BaseGameAdapter
from core.interfaces import LocalAdvisory
from core.models import (
    Capabilities,
    CoordSystem,
    EconomyState,
    HudHint,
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


from .evasion_copilot import _parse_optional_bool, _parse_optional_float, to_unified_telemetry_frame
from .mission_guidance import MissionCoordinator
from .rag_retriever import ASSASSINATION_KEYS, SCRIPT_TO_APPROACH, resolve_catalog_key, story_knowledge


GTA5_COORD_SYSTEM = CoordSystem(
    up_axis="z",
    handedness="right",
    unit="meter",
    yaw_zero="north_+y",
)


def _legacy_extension(value: Any) -> Any:
    def is_scalar(item: Any) -> bool:
        return isinstance(item, (str, bool)) or _parse_optional_float(item) is not None

    if isinstance(value, dict):
        scalars = {key: item for key, item in value.items() if is_scalar(item)}
        return dict(list(scalars.items())[:8]) or None
    if isinstance(value, list):
        return [{"name": item["name"]} for item in value[:12]
                if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]]
    return value if is_scalar(value) else None


_PROTAGONIST_ZH = {
    "Michael": "麦克",
    "Franklin": "富兰克林",
    "Trevor": "崔佛",
}


def _build_hud_status_and_accent(frame: dict[str, Any], coord: Any) -> tuple[str, str]:
    ext = frame.get("extensions") or {}
    protagonist_en = str(ext.get("protagonist") or "").title()
    protagonist_zh = _PROTAGONIST_ZH.get(protagonist_en, "")
    region = frame.get("region") or {}
    zone = region.get("zone_name") or region.get("sub_zone") or region.get("zone_id") or ""
    in_vehicle = ext.get("in_vehicle")
    locomotion = "驾驶中" if in_vehicle is True else ("步行" if in_vehicle is False else "")
    wanted = ext.get("wanted_level")
    is_wanted = isinstance(wanted, int) and wanted > 0
    if is_wanted:
        evasion_phase = coord.evasion.phase_label if coord and coord.evasion else ""
        wanted_txt = f"{wanted}星" + (f" · {evasion_phase}" if evasion_phase else "")
    elif wanted == 0:
        wanted_txt = "0星"
    else:
        wanted_txt = ""
    status_line = " · ".join(filter(None, (protagonist_zh, zone, locomotion, wanted_txt))) or "在线遥测"

    if is_wanted:
        accent_key = "wanted"
    elif protagonist_zh:
        accent_key = protagonist_en.lower()
    elif frame.get("objective"):
        accent_key = "mission_gold"
    else:
        accent_key = "franklin"
    return status_line, accent_key


def _vec3(data: Any) -> Vec3 | None:
    if not isinstance(data, dict):
        return None
    x, y, z = (_parse_optional_float(data.get(axis)) for axis in "xyz")
    if x is not None and y is not None and z is not None:
        return Vec3(x=x, y=y, z=z)
    return None


class Gta5Adapter(BaseGameAdapter):
    """Bridge locally exported Story Mode telemetry into the common frame."""

    game_id = "gta5"

    def __init__(self, source: Path | None = None) -> None:
        self.source = source
        self.coordinator = MissionCoordinator()
        self._last_briefing: tuple[str, str | None] | None = None
        self._source_session: str | None = None
        self._legacy_session = uuid4().hex
        self._attempt = 0
        self._stock_task: str | None = None
        self._recent_stock: tuple[str, float] | None = None

    def answer_question(self, question: str, frame: TelemetryFrame | None) -> HudHint | None:
        q = question.casefold()
        data = story_knowledge()
        market = data["stock_market"]
        missions = data["missions"]
        active = (frame.extensions or {}).get("mission_key") if frame else None
        if not active and self._recent_stock and time.monotonic() < self._recent_stock[1]:
            active = self._recent_stock[0]
        words = set(re.findall("[a-z]+", q))
        matches = set()
        ticker = False
        for candidate in ASSASSINATION_KEYS:
            mission = missions[candidate]
            for word in (*mission["stock_keywords"], *mission["aliases"], mission["name"]):
                if word.isascii() and word.isupper() and word.lower() in words:
                    ticker = True
                    matches.add(candidate)
                elif not word.isupper() and word.casefold() in q:
                    matches.add(candidate)
        if not (ticker or re.search(r"炒股|股票|股市|股价|买.*股|投资组合|反弹股|bawsaq|lcn|21亿", q)
                or ((matches or active in ASSASSINATION_KEYS or "暗杀" in q or "莱斯特" in q)
                    and re.search(r"买|卖|抄底|止盈|涨|跌|反弹|收益|回报|峰值|赚钱|投资|错过|重玩", q))):
            return None
        key = next(iter(matches)) if len(matches) == 1 else None
        if not matches and active in ASSASSINATION_KEYS and not re.search("全部|顺序|五个|五次", q):
            key = active
        title = "莱斯特 · 炒股顺序"
        body = market["overview"]
        if re.search(r"离线|断网|打不开|进不去|连不上|不可用|维护|不刷新|没网|单机版", q):
            title, body = "交易所不可用", market["offline"]
        elif key:
            mission = missions[key]
            title = mission["title_zh"] + " · 股票"
            body = "\n".join(row["timing"] + " " + row["action"] for row in mission["stock_guide"])
            if re.search(r"错过|忘了|没买|重玩", q):
                body += "\n" + market["missed"]
            elif re.search(r"卖|多久|几天|峰|收益|涨幅|回报|现在", q):
                body += "\n" + market["peak"]
            else:
                body += "\n三位主角分开操作，按各自投资组合的实际涨幅判断。"
        elif re.search(r"错过|忘了|没买|重玩", q):
            title, body = "错过买点", market["missed"]
        elif re.search(r"卖|多久|几天|峰|收益|回报|涨幅", q):
            title, body = "怎么判断卖点", market["peak"]
        elif re.search(r"手机|怎么操作|账户|持仓|在哪买|怎么买|三人|三位|角色", q):
            title, body = "手机交易与角色切换", market["trade"]
        return HudHint(game_id=self.game_id, title=title, body=body, ttl_sec=18)

    def read_raw(self) -> dict[str, Any] | None:
        try:
            raw = json.loads((self.source or _default_source()).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    def transform(self, raw: dict[str, Any]) -> TelemetryFrame:
        native = "location" in raw or "active_mission_script" in raw
        frame = self._transform_shvdn(raw) if native else self._transform_flat(raw)
        if not native:
            source = raw.get("source_session")
            frame.extensions["guide_scope"] = json.dumps([
                source if isinstance(source, str) and source else self._legacy_session,
                "flat", raw.get("mission_name") or None,
            ], separators=(",", ":"))
        if native and isinstance(raw.get("source_session"), str):
            frame.extensions["source_session"] = raw["source_session"]
        collected = raw.get("collected_item_ids")
        if isinstance(collected, list):
            frame.extensions["collected_item_ids"] = [item for item in collected if isinstance(item, str) and item]
            status = raw.get("collection_status")
            if isinstance(status, str):
                frame.extensions["collection_status"] = status
        if raw.get("waypoint_ready") is True and native:
            frame.extensions["waypoint_session"] = raw.get("source_session")
            frame.extensions["waypoint_receipt"] = raw.get("waypoint_receipt")
            letters = sum(key.startswith("letter_scrap_") for key in frame.extensions.get("collected_item_ids", []))
            if raw.get("letters_active") is False and not letters:
                frame.extensions["waypoint_note"] = "暂未检测到信件脚本。若碎片未出现，可完成《有借有还》后再试。"
            elif isinstance(collected, list) and "packages" not in str(raw.get("collection_status")):
                frame.extensions["waypoint_note"] = f"信件碎片已收集 {letters}/50。列表已隐藏确认完成的点位。"
        return frame

    def _transform_shvdn(self, raw: dict[str, Any]) -> TelemetryFrame:
        if "schema_version" in raw or "pose" in raw:
            raise ValueError("Expected a raw SHVDN frame")
        for field in ("location", "player_status"):
            if raw.get(field) is not None and not isinstance(raw[field], dict):
                raise ValueError(f"SHVDN {field} must be an object")
        source_session = raw.get("source_session")
        if not isinstance(source_session, str) or not source_session:
            source_session = self._legacy_session
        if source_session != self._source_session:
            self.coordinator = MissionCoordinator()
            self._last_briefing = None
            self._source_session = source_session
            self._attempt = 0
            self._recent_stock = None
            self._stock_task = None
        script = str(raw.get("active_mission_script") or "")
        active = raw.get("is_mission_active") is True
        key = resolve_catalog_key(script) if active else None
        entry = story_knowledge().get("missions", {}).get(key, {})
        # Legacy plugins can report a loaded cutscene during normal driving.
        if raw.get("is_cutscene_active") is True and raw.get("is_player_control_on") is True:
            raw = dict(raw, is_cutscene_active=False)
        paused = raw.get("is_cutscene_active") is True
        coord = self.coordinator.evaluate(raw) if not paused else None
        mission = coord.mission if coord else None
        goal = mission.current_goal if mission and mission.stage_confidence == "confirmed" and mission.stage_id else None
        objective_id = mission.stage_id if goal and key else None
        title = entry.get("title_zh")
        frame = to_unified_telemetry_frame(
            raw, chapter=entry.get("chapter") or self.coordinator.story_chapter, mission_key=key,
            objective_id=objective_id, objective_text=title,
        )
        if raw.get("transport") == "http_push":
            frame["source"]["transport"] = "http_push"
        route = SCRIPT_TO_APPROACH.get(script.lower())
        if frame["objective"] and key:
            quest_ids = [key] + ([f"{key}:{route}"] if route else [])
            frame["objective"]["sub_objectives"] = [{"id": item, "kind": "quest"} for item in quest_ids]
        if coord:
            if coord.reset_reason:
                self._attempt += 1
            pending = active and not objective_id and mission.phase != "failure_or_retry"
            reminder = mission.reminder if not coord.evasion.active else None
            reminder_title = None
            if not active:
                self._last_briefing = None
                if self._stock_task and not self._recent_stock:
                    self._recent_stock = (self._stock_task, time.monotonic() + 120)
                if self._recent_stock and time.monotonic() >= self._recent_stock[1]:
                    self._stock_task = self._recent_stock = None
                if self._stock_task and not coord.evasion.active and not reminder:
                    previous = story_knowledge()["missions"][self._stock_task]
                    reminder_title = previous["title_zh"] + " · 股票"
                    reminder = "若任务已完成，请检查投资组合。\n" + previous["stock_guide"][1]["action"]
                    self._stock_task = None
            elif key and mission.briefing and self._last_briefing != (key, route):
                self._last_briefing = (key, route)
                reminder_title = "任务红线与金牌"
                reminder = "\n".join(filter(None, (reminder, mission.briefing)))
            if active:
                self._recent_stock = None
                self._stock_task = key if key in ASSASSINATION_KEYS else None
            frame["extensions"].update(
                mission_approach=route,
                mission_briefing=mission.briefing or None,
                mission_stage_label=mission.substage_label,
                evasion_phase=coord.evasion.phase,
                evasion_action=coord.evasion.primary_action if coord.evasion.active else None,
                preserve_vehicle_reason=mission.constraints.preserve_vehicle_reason,
                guidance_title=coord.hud_title,
                guidance_direction=coord.l1_text,
                guidance_approach=coord.l2_text,
                guidance_walkthrough=coord.l3_text,
                guidance_bearing=coord.evasion.relative_bearing_deg if coord.primary_source != "mission" else None,
                guidance_source=mission.source_ref,
                guidance_has_evidence=active or not mission.knowledge_gap or coord.evasion.wanted_level > 0 or bool(reminder),
                guidance_reminder=reminder,
                guidance_reminder_title=reminder_title,
                stage_confidence=mission.stage_confidence,
                objective_stage=goal,
                guide_objective_pending=pending,
            )
        frame["extensions"]["guide_scope"] = json.dumps(
            [self._source_session, self._attempt, script if active else None], separators=(",", ":"),
        )
        status_line, accent_key = _build_hud_status_and_accent(frame, coord)
        frame["extensions"]["hud_status_line"] = status_line
        frame["extensions"]["hud_accent_key"] = accent_key
        return validate_telemetry_dict(frame)

    def build_local_advisory(self, frame: TelemetryFrame) -> LocalAdvisory | None:
        ext = frame.extensions or {}
        if not ext.get("guidance_has_evidence") or ext.get("is_cutscene_active"):
            return None
        return LocalAdvisory(
            title=ext["guidance_title"], direction=ext["guidance_direction"],
            approach=ext["guidance_approach"], walkthrough=ext["guidance_walkthrough"],
            direction_deg=ext.get("guidance_bearing"), source_ref=ext.get("guidance_source"),
            reminder=ext.get("guidance_reminder"), reminder_title=ext.get("guidance_reminder_title"),
        )

    def _transform_flat(self, raw: dict[str, Any]) -> TelemetryFrame:
        pos = _vec3(raw.get("position"))
        health, max_health, armor, heading = (
            _parse_optional_float(raw.get(field)) for field in ("health", "max_health", "armor", "heading_yaw_deg")
        )
        chapter = raw.get("chapter")
        chapter = chapter if type(chapter) is int and 1 <= chapter <= 6 else None
        mission_name = raw.get("mission_name") or None
        zone_id, zone_name = raw.get("zone_code") or None, raw.get("zone_name") or None
        ratio = (
            health / max_health
            if health is not None and max_health is not None and max_health > 0
            else None
        )
        currencies = {key: value for key in ("cash", "bank")
                      if (value := _parse_optional_float(raw.get(key))) is not None}

        frame_dict: dict[str, Any] = {
            "schema_version": "1.0",
            "game_id": self.game_id,
            "timestamp": raw.get("timestamp") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": SourceInfo(
                adapter="scripthookv_bridge",
                transport=raw.get("transport") or "http_push",
                engine="RAGE",
            ).model_dump(mode="json"),
            "capabilities": Capabilities(
                position=pos is not None,
                heading=heading is not None,
                camera=False,
                vitals=any(value is not None for value in (health, max_health, armor)),
                objective=mission_name is not None,
                region=any(value is not None for value in (zone_id, zone_name, chapter)),
                economy=bool(currencies),
                entities=False,
                screen_capture=True,
            ).model_dump(mode="json"),
            "session": SessionState(
                mode=raw.get("mode") or "story",
                in_combat=_parse_optional_bool(raw.get("in_combat")),
            ).model_dump(mode="json"),
            "region": RegionState(
                zone_id=zone_id, zone_name=zone_name, chapter=chapter,
            ).model_dump(mode="json"),
            "pose": Pose(
                position=pos,
                heading_yaw_deg=heading,
                coord_system=GTA5_COORD_SYSTEM,
            ).model_dump(mode="json"),
            "vitals": VitalsState(
                health=health,
                max_health=max_health,
                health_ratio=ratio,
                extra={"armor": armor} if armor is not None else None,
            ).model_dump(mode="json"),
            "objective": ObjectiveState(current_text=mission_name).model_dump(mode="json") if mission_name else None,
            "economy": EconomyState(currencies=currencies or None).model_dump(mode="json"),
            "extensions": {
                "wanted_level": raw.get("wanted_level"),
                "in_vehicle": raw.get("in_vehicle"),
                "vehicle_name": raw.get("vehicle_name"),
                "waypoint": _legacy_extension(raw.get("waypoint")),
                "stocks": _legacy_extension(raw.get("stocks")),
            },
        }
        return validate_telemetry_dict(frame_dict)



def _default_source() -> Path:
    filename = "gtav_ai_telemetry.json"
    path = Path(tempfile.gettempdir()) / filename
    if os.name == "nt" and not path.is_file():
        user_temp = Path.home() / "AppData" / "Local" / "Temp" / filename
        if user_temp.is_file():
            return user_temp
    return path


def _fresh_frame(raw: dict[str, Any] | None) -> bool:
    ts = (raw or {}).get("timestamp")
    if not isinstance(ts, (float, int)) or isinstance(ts, bool):
        return False
    seconds = ts / 1000.0 if ts > 1e11 else ts
    return -2.0 <= time.time() - seconds < 5.0


async def run_bridge(adapter: Gta5Adapter, server_url: str, interval: float) -> None:
    base = server_url.rstrip("/")
    last_timestamp = None
    stale_sent = True
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as client:
        while True:
            raw = adapter.read_raw()
            try:
                if raw and _fresh_frame(raw) and raw["timestamp"] != last_timestamp:
                    frame = adapter.transform(raw)
                    advisory = adapter.build_local_advisory(frame)
                    if advisory is not None:
                        frame.extensions["local_advisory"] = advisory.model_dump(exclude_none=True)
                    async with client.post(f"{base}/api/v1/telemetry", json=frame.model_dump(mode="json")) as response:
                        response.raise_for_status()
                    last_timestamp = raw["timestamp"]
                    stale_sent = False
                elif not _fresh_frame(raw) and not stale_sent:
                    # A gap retires the dialogue, but is not a mission completion.
                    stale = adapter._transform_flat({}).model_copy(update={"extensions": {"telemetry_stale": True}})
                    async with client.post(f"{base}/api/v1/telemetry", json=stale.model_dump(mode="json")) as response:
                        response.raise_for_status()
                    stale_sent = True
                    last_timestamp = None
            except (aiohttp.ClientError, TimeoutError) as exc:
                # Retry the latest sample and avoid posting a backlog after a network interruption.
                print(f"[gta5] Local server: {exc}", flush=True)
                await asyncio.sleep(1.0)
            await asyncio.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="GTA V Story Mode telemetry bridge")
    parser.add_argument("--source", type=Path, help="Override the SHVDN telemetry file")
    parser.add_argument("--server", default="http://127.0.0.1:17890")
    parser.add_argument("--interval", type=float, default=0.25)
    parser.add_argument("--once", action="store_true", help="Convert one frame to JSON without opening a server connection")
    args = parser.parse_args()
    adapter = Gta5Adapter(source=args.source)
    if args.once:
        raw = adapter.read_raw()
        if raw is None:
            parser.error("No readable GTA telemetry frame")
        print(adapter.transform(raw).model_dump_json(indent=2))
        return
    try:
        asyncio.run(run_bridge(adapter, args.server, max(0.2, args.interval)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
