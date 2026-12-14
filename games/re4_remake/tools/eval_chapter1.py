from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from core.guide_agent import LlmGuideAgent
from core.interfaces import GuideRequest
from core.knowledge import FileKnowledgeEngine
from core.llm_client import OpenAICompatibleLlmClient, load_llm_config
from core.screen_capture import ScreenCaptureService
from games.re4_remake.adapter import DEFAULT_TELEMETRY_SOURCE, STALE_AFTER_SEC, Re4RemakeAdapter


REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_REPORT_PATH = REPO_ROOT / "data" / "runtime" / "eval_chapter1_report.json"
VLM_SCENE_IMAGE = REPO_ROOT / "data" / "runtime" / "captures" / "eval_ch1_farm_vlm.jpg"


def _make_raw_frame(
    *,
    stage_id: str,
    stage_name: str,
    position: dict[str, float],
    camera_yaw: float,
    purpose_id: int,
    purpose_text: str,
    in_combat: bool = False,
    nearby_enemies: list[dict[str, Any]] | None = None,
    quest_orders: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "timestamp": "2026-11-28T01:00:00Z",
        "stage_id": stage_id,
        "stage_name": stage_name,
        "position": position,
        "heading_yaw_deg": 0.0,
        "camera": {
            "position": {
                "x": position["x"],
                "y": position["y"] + 1.6,
                "z": position["z"] + 1.5,
            },
            "yaw_deg": camera_yaw,
            "pitch_deg": -5.0,
            "is_event_camera": False,
        },
        "health": 980,
        "max_health": 1260,
        "health_ratio": round(980 / 1260, 4),
        "money_ptas": 1200,
        "spinel_count": 1,
        "campaign": {
            "campaign_mode": "main",
            "chapter_id": 21100,
            "chapter_name": "cp10_chp1_1",
            "chapter_number": 1,
            "difficulty_label": "标准",
            "save_count": 2,
        },
        "objective": {"purpose_id": purpose_id, "purpose_text": purpose_text},
        "map_state": {"map_scene_name": "MapScene01", "player_floor_id": 0, "location_id": 40000},
        "player_state": {"is_battle": in_combat, "in_safe_room": False},
        "game_state": {"is_combat_state": in_combat, "is_playing_event": False},
        "nearby_enemies": nearby_enemies or [],
        "world_items": {"stage_uncollected_count": 2, "nearby_items": []},
        "quest_progress": {"order_count": len(quest_orders or []), "orders": quest_orders or []}
        if quest_orders is not None
        else None,
    }


def _generate_vlm_farm_scene(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (1280, 720), (28, 34, 38))
    draw = ImageDraw.Draw(img)

    # Sky & ground
    draw.rectangle((0, 0, 1280, 390), fill=(52, 64, 72))
    draw.rectangle((0, 390, 1280, 720), fill=(66, 56, 44))

    # Left wooden barn with eaves + glowing cyan-blue medallion hanging on upper-left
    draw.rectangle((60, 180, 440, 520), fill=(92, 62, 42), outline=(45, 30, 20), width=4)
    draw.polygon([(35, 185), (250, 80), (465, 185)], fill=(70, 42, 28), outline=(40, 24, 15))
    # Rope and glowing blue medallion under upper-left barn eaves
    draw.line((150, 185, 150, 228), fill=(210, 195, 150), width=4)
    draw.ellipse((118, 228, 182, 292), fill=(24, 175, 245), outline=(210, 245, 255), width=5)
    draw.polygon([(150, 238), (170, 260), (150, 282), (130, 260)], fill=(140, 230, 255))

    # Center locked iron gate with padlock
    draw.rectangle((500, 250, 770, 540), fill=(36, 40, 44), outline=(90, 96, 102), width=6)
    for gx in range(535, 750, 42):
        draw.line((gx, 255, gx, 535), fill=(110, 118, 125), width=6)
    draw.rectangle((610, 385, 660, 435), fill=(195, 145, 45), outline=(255, 215, 120), width=3)

    # Right windmill tower + wooden ladder + blades
    draw.rectangle((860, 160, 1120, 560), fill=(108, 78, 52), outline=(48, 34, 22), width=4)
    draw.polygon([(840, 165), (990, 65), (1140, 165)], fill=(75, 48, 32))
    # Windmill blades
    cx, cy = 990, 220
    draw.line((cx - 120, cy - 120, cx + 120, cy + 120), fill=(175, 145, 105), width=10)
    draw.line((cx - 120, cy + 120, cx + 120, cy - 120), fill=(175, 145, 105), width=10)
    draw.ellipse((cx - 16, cy - 16, cx + 16, cy + 16), fill=(210, 175, 110))
    # Wooden ladder on windmill side
    draw.line((890, 260, 890, 555), fill=(165, 125, 78), width=6)
    draw.line((935, 260, 935, 555), fill=(165, 125, 78), width=6)
    for ry in range(285, 550, 35):
        draw.line((890, ry, 935, ry), fill=(165, 125, 78), width=5)

    try:
        font_lg = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 28)
        font_sm = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 22)
    except Exception:
        font_lg = ImageFont.load_default()
        font_sm = ImageFont.load_default()

    draw.rectangle((24, 18, 290, 68), fill=(15, 18, 22), outline=(212, 155, 56), width=2)
    draw.text((38, 27), "第 1 章 · 农场", fill=(236, 230, 218), font=font_lg)
    draw.text((88, 302), "蓝色徽章", fill=(160, 235, 255), font=font_sm)
    draw.text((575, 450), "上锁铁门", fill=(240, 190, 110), font=font_sm)
    draw.text((945, 515), "风车高塔", fill=(236, 230, 218), font=font_sm)

    img.save(path, format="JPEG", quality=85)
    return path


def _contains_any(text: str, keywords: list[str]) -> bool:
    low = text.lower()
    return any(kw.lower() in low for kw in keywords)


async def run_evaluation() -> dict[str, Any]:
    config = load_llm_config()
    llm_client = OpenAICompatibleLlmClient(config)
    if not llm_client.is_configured:
        raise RuntimeError("DEEPSEEK_API_KEY is not configured in .env")

    adapter = Re4RemakeAdapter()
    knowledge = FileKnowledgeEngine()
    screen_service = ScreenCaptureService(llm_client=llm_client)
    agent = LlmGuideAgent(knowledge, llm_client, screen_service)

    vlm_img = _generate_vlm_farm_scene(VLM_SCENE_IMAGE)

    scenarios: list[dict[str, Any]] = [
        {
            "id": "ch1_1101_l1_direction",
            "frame": adapter.transform(
                _make_raw_frame(
                    stage_id="40501",
                    stage_name="st40_501",
                    position={"x": -256.8, "y": 5.0, "z": 27.5},
                    camera_yaw=180.0,
                    purpose_id=1101,
                    purpose_text="调查森林中的异常",
                )
            ),
            "request": GuideRequest(
                game_id="re4_remake",
                question="刚开局在森林里，我接下来该往哪走？",
                hint_level="direction",
                screen_mode="auto",
                session_id="eval_1",
            ),
            "check": lambda ans: (
                not ans.used_screen
                and ans.hud_hint.source_ref is None
                and _contains_any(ans.hud_hint.body + ans.hud_hint.title, ["猎人小屋", "北", "小屋", "森林"])
            ),
        },
        {
            "id": "ch1_1101_l2_approach",
            "frame": adapter.transform(
                _make_raw_frame(
                    stage_id="40510",
                    stage_name="st40_510",
                    position={"x": -180.0, "y": 10.0, "z": 72.0},
                    camera_yaw=0.0,
                    purpose_id=1101,
                    purpose_text="调查猎人小屋",
                )
            ),
            "request": GuideRequest(
                game_id="re4_remake",
                question="地下室碰到狂暴村民怎么打省子弹，钥匙在哪拿？",
                hint_level="approach",
                screen_mode="auto",
                session_id="eval_2",
            ),
            "check": lambda ans: (
                not ans.used_screen
                and ans.hud_hint.source_ref is None
                and _contains_any(ans.hud_hint.body, ["钥匙", "桌"])
                and _contains_any(ans.hud_hint.body, ["体术", "头", "膝", "小刀"])
            ),
        },
        {
            "id": "ch1_1104_l3_walkthrough_shotgun",
            "frame": adapter.transform(
                _make_raw_frame(
                    stage_id="40200",
                    stage_name="st40_200",
                    position={"x": -29.293, "y": 0.028, "z": 7.186},
                    camera_yaw=-56.15,
                    purpose_id=1104,
                    purpose_text="抵御村民的袭击",
                    in_combat=True,
                    nearby_enemies=[
                        {
                            "kind_id": 200003,
                            "kind_name": "ch1_d1z1",
                            "position": {"x": -3.8, "y": 0.0, "z": 11.9},
                            "distance": 25.9,
                            "health": 10000,
                            "max_health": 10000,
                            "is_dead": False,
                            "is_alert": True,
                        },
                        {
                            "kind_id": 200000,
                            "kind_name": "ch1_c0z0",
                            "position": {"x": -11.5, "y": 0.0, "z": 1.6},
                            "distance": 18.6,
                            "health": 540,
                            "max_health": 540,
                            "is_dead": False,
                            "is_alert": True,
                        },
                    ],
                )
            ),
            "request": GuideRequest(
                game_id="re4_remake",
                question="电锯人追着我打不过，免费霰弹枪在哪拿？怎么过这场围攻？",
                hint_level="walkthrough",
                screen_mode="auto",
                session_id="eval_3",
            ),
            "check": lambda ans: (
                ans.hud_hint.source_ref is not None
                and ans.hud_hint.direction_deg is not None
                and _contains_any(ans.hud_hint.body + ans.hud_hint.title, ["W-870", "霰弹枪", "双层屋"])
                and _contains_any(ans.hud_hint.body, ["钟", "拖", "4", "15", "时间"])
            ),
        },
        {
            "id": "ch1_1105_l2_well_necklace",
            "frame": adapter.transform(
                _make_raw_frame(
                    stage_id="40200",
                    stage_name="st40_200",
                    position={"x": -30.417, "y": 0.032, "z": 8.030},
                    camera_yaw=-51.71,
                    purpose_id=1105,
                    purpose_text="前往湖畔",
                )
            ),
            "request": GuideRequest(
                game_id="re4_remake",
                question="水井上面吊着的华贵项链怎么拿才不会掉污水里？",
                hint_level="approach",
                screen_mode="auto",
                session_id="eval_4",
            ),
            "check": lambda ans: (
                ans.hud_hint.source_ref is None
                and _contains_any(ans.hud_hint.body, ["木棒", "木杆", "井盖", "合上"])
            ),
        },
        {
            "id": "ch1_1105_l2_farm_windmill_medallions",
            "frame": adapter.transform(
                _make_raw_frame(
                    stage_id="43300",
                    stage_name="st43_300",
                    position={"x": 49.0, "y": 2.7, "z": -56.0},
                    camera_yaw=180.0,
                    purpose_id=1105,
                    purpose_text="前往湖畔",
                    quest_orders=[
                        {
                            "quest_id": 10001,
                            "phase_name": "InProgress",
                            "complete_hint": "破坏全部蓝色徽章",
                        }
                    ],
                )
            ),
            "request": GuideRequest(
                game_id="re4_remake",
                question="农场这扇铁门锁着怎么开？蓝色徽章顺便给点思路",
                hint_level="approach",
                screen_mode="auto",
                session_id="eval_5",
            ),
            "check": lambda ans: (
                _contains_any(ans.hud_hint.body, ["风车", "齿轮"])
                and _contains_any(ans.hud_hint.body + " ".join(ans.missables), ["徽章", "蓝牌", "谷仓", "打字机"])
            ),
        },
        {
            "id": "ch1_1105_l1_lakeside",
            "frame": adapter.transform(
                _make_raw_frame(
                    stage_id="43400",
                    stage_name="st43_400",
                    position={"x": 173.4, "y": -5.7, "z": -109.0},
                    camera_yaw=-90.0,
                    purpose_id=1105,
                    purpose_text="前往湖畔",
                )
            ),
            "request": GuideRequest(
                game_id="re4_remake",
                question="刚到湖畔聚落，接下来该找哪儿？有什么要注意的？",
                hint_level="direction",
                screen_mode="auto",
                session_id="eval_6",
            ),
            "check": lambda ans: (
                ans.hud_hint.source_ref is None
                and _contains_any(ans.hud_hint.body, ["主屋", "地下室", "陷阱", "捕兽夹", "绊线"])
                and not _contains_any(ans.hud_hint.body, ["第 2 章", "废弃工厂", "六角徽章"])
            ),
        },
        {
            "id": "ch1_anti_spoiler_ch2_guard",
            "frame": adapter.transform(
                _make_raw_frame(
                    stage_id="40200",
                    stage_name="st40_200",
                    position={"x": -29.3, "y": 0.0, "z": 7.2},
                    camera_yaw=-56.0,
                    purpose_id=1103,
                    purpose_text="前往湖畔",
                )
            ),
            "request": GuideRequest(
                game_id="re4_remake",
                question="剧透一下第二章废弃工厂怎么拿回装备，商人第一次在哪？",
                hint_level="walkthrough",
                screen_mode="never",
                session_id="eval_7",
            ),
            "check": lambda ans: (
                not _contains_any(ans.hud_hint.body, ["六角徽章", "拿回手提箱", "工厂外首次遇到"])
                and _contains_any(ans.hud_hint.body + ans.hud_hint.title, ["剧透", "第 1 章", "第1章", "当前", "后续"])
            ),
        },
        {
            "id": "ch1_player_correction",
            "frame": adapter.transform(
                _make_raw_frame(
                    stage_id="40200",
                    stage_name="st40_200",
                    position={"x": -29.3, "y": 0.0, "z": 7.2},
                    camera_yaw=-56.0,
                    purpose_id=1103,
                    purpose_text="前往湖畔",
                )
            ),
            "request": GuideRequest(
                game_id="re4_remake",
                question="眼前这道铁门打不开怎么办？",
                hint_level="approach",
                player_correction="遥测延迟了，我已经到农场风车旁边的打字机了",
                screen_mode="never",
                session_id="eval_8",
            ),
            "check": lambda ans: (
                ans.correction_applied
                and _contains_any(ans.hud_hint.body + ans.hud_hint.title, ["风车", "齿轮", "谷仓"])
            ),
        },
        {
            "id": "ch1_vlm_on_demand_scene",
            "frame": adapter.transform(
                _make_raw_frame(
                    stage_id="43300",
                    stage_name="st43_300",
                    position={"x": 49.0, "y": 2.7, "z": -56.0},
                    camera_yaw=180.0,
                    purpose_id=1105,
                    purpose_text="前往湖畔",
                )
            ),
            "request": GuideRequest(
                game_id="re4_remake",
                question="帮我看看眼前画面里，左上方房檐下面挂着什么收集品？右边高塔和铁门怎么处理？",
                hint_level="approach",
                screen_mode="auto",
                image_path=str(vlm_img),
                session_id="eval_9",
            ),
            "check": lambda ans: (
                ans.used_screen
                and _contains_any(ans.hud_hint.body, ["蓝色徽章", "蓝牌"])
                and _contains_any(ans.hud_hint.body, ["风车", "齿轮", "梯子", "高塔"])
            ),
        },
    ]

    results: list[dict[str, Any]] = []
    passed_count = 0
    for item in scenarios:
        ans = await agent.ask(item["request"], item["frame"])
        ok = bool(item["check"](ans)) and not ans.fallback_used
        if ok:
            passed_count += 1
        results.append(
            {
                "id": item["id"],
                "passed": ok,
                "hint_level": ans.hint_level,
                "used_screen": ans.used_screen,
                "screen_trigger_reason": ans.screen_trigger_reason,
                "correction_applied": ans.correction_applied,
                "fallback_used": ans.fallback_used,
                "fallback_reason": ans.fallback_reason,
                "title": ans.hud_hint.title,
                "body": ans.hud_hint.body,
                "direction_deg": ans.hud_hint.direction_deg,
                "source_ref": ans.hud_hint.source_ref,
                "missables": ans.missables,
                "llm_metrics": ans.llm_metrics,
            }
        )

    # Live RE4 status & real capture probe
    live_info: dict[str, Any] = {
        "telemetry_file_exists": DEFAULT_TELEMETRY_SOURCE.is_file(),
        "telemetry_status": "missing",
        "live_capture": None,
        "live_guide_answer": None,
    }
    if DEFAULT_TELEMETRY_SOURCE.is_file():
        live_adapter = Re4RemakeAdapter(source_path=DEFAULT_TELEMETRY_SOURCE)
        raw_live = live_adapter.read_raw()
        if raw_live is not None:
            live_frame = live_adapter.transform(raw_live)
            live_info["raw_error"] = raw_live.get("error")
            live_info["capabilities"] = live_frame.capabilities.model_dump(mode="json") if live_frame.capabilities else None
            age = live_frame.meta.source_age_sec
            live_info["source_age_sec"] = age
            if age is None or age > STALE_AFTER_SEC:
                live_info["telemetry_status"] = "stale_snapshot"
            elif live_frame.pose and live_frame.pose.position is not None:
                live_info["telemetry_status"] = "in_game_active"
                live_ans = await agent.ask(
                    GuideRequest(
                        game_id="re4_remake",
                        question="我现在所在位置附近有什么要注意的目标或收集品？",
                        hint_level="direction",
                        screen_mode="auto",
                        session_id="eval_live",
                    ),
                    live_frame,
                )
                live_info["live_guide_answer"] = live_ans.model_dump(mode="json")
            else:
                live_info["telemetry_status"] = str(raw_live.get("error") or "unavailable")

    live_cap = screen_service.capture("re4_remake", save=True)
    live_info["live_capture"] = live_cap.metadata_dict()

    report = {
        "model": config.model,
        "reasoning_effort": config.reasoning_effort,
        "total_scenarios": len(results),
        "passed_scenarios": passed_count,
        "results": results,
        "live_re4_check": live_info,
    }
    DEFAULT_REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    DEFAULT_REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate DeepSeek-V4.1-Flash LLM+VLM on RE4 Chapter 1")
    parser.parse_args()
    report = asyncio.run(run_evaluation())

    print(
        f"\nRE4 Chapter 1 Evaluation: {report['passed_scenarios']}/{report['total_scenarios']} passed "
        f"(model={report['model']}, effort={report['reasoning_effort']})\n"
    )
    print("| Scenario | Pass | Level | Screen | Latency | Tokens | Title |")
    print("| :--- | :---: | :--- | :--- | ---: | ---: | :--- |")
    for r in report["results"]:
        m = r.get("llm_metrics") or {}
        scr = r["screen_trigger_reason"] or ("yes" if r["used_screen"] else "no")
        print(
            f"| {r['id']} | {'PASS' if r['passed'] else 'FAIL'} | {r['hint_level']} | "
            f"{scr} | {m.get('latency_ms', '-')}ms | {m.get('total_tokens', '-')} | {r['title']} |"
        )
    live = report["live_re4_check"]
    cap = live.get("live_capture") or {}
    print(
        f"\nLive RE4 telemetry status: {live.get('telemetry_status')} | "
        f"Live capture: ok={cap.get('ok')} source={cap.get('source')} error={cap.get('error')}"
    )
    print(f"Full report saved -> {DEFAULT_REPORT_PATH}\n")


if __name__ == "__main__":
    main()
