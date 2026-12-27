"""Zero-game interactive GTA V demo replay & headless verifier.

Replays four authentic GTA V Story Mode scenarios through the REAL Gta5Adapter,
FileKnowledgeEngine, core.server, and PyQt6 HudAppController without requiring
GTA V to be installed or running:
  1. complications : 《节外生枝》潜行入屋（L1 金牌 -> L2 思路 -> L3 动态3D导航）
  2. jewelry       : 《侦察珠宝店》一拍三金牌机位 + 工地天台拍通风口
  3. evasion       : 3 星通缉实时消星副驾（首选/备选避险点 + 爆胎车损 + 脱警）
  4. collectibles  : 自由探索·戴维斯信件碎片 08（列表导航 -> 藏点问答 -> 拾取消点）

Usage:
    python -m games.gta5.tools.demo_replay
    python -m games.gta5.tools.demo_replay --scene complications
    python -m games.gta5.tools.demo_replay --auto-play
    python -m games.gta5.tools.demo_replay --self-test
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import signal
import socket
import sys
import tempfile
import threading
import time
from typing import Any
from uuid import uuid4

import aiohttp
from aiohttp import web

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.adapter_base import GAMES_DIR, discover_push_adapters
from core.guide_agent import LlmGuideAgent
from core.hotkeys import load_hotkey_bindings
from core.hud_overlay import HudAppController
from core.knowledge import FileKnowledgeEngine
from core.llm_client import LlmResponse, OpenAICompatibleLlmClient, load_llm_config
from core.screen_capture import CapturedFrame, ScreenCaptureService
from core.server import create_app
from core.state_hub import StateHub


@dataclass(frozen=True)
class ReplayStep:
    label: str
    narration: str
    raw_frame: dict[str, Any]
    duration_sec: float = 6.0


@dataclass(frozen=True)
class ReplayAct:
    act_id: str
    title: str
    summary: str
    steps: tuple[ReplayStep, ...]


def _make_raw(
    *,
    session_id: str,
    protagonist: str,
    script: str,
    is_mission: bool,
    zone_code: str,
    zone_name: str,
    street_name: str,
    x: float,
    y: float,
    z: float,
    heading: float,
    chapter: int = 1,
    interior_id: int = 0,
    hp: int = 100,
    max_hp: int = 100,
    armor: int = 50,
    wanted_level: int = 0,
    vehicle: str = "On Foot",
    speed_mps: float = 0.0,
    in_police_sight: bool = False,
    stars_flashing: bool = False,
    any_tyre_burst: bool = False,
    tyres_burst_count: int = 0,
    burst_wheel_ids: list[int] | None = None,
    engine_health: float | None = None,
    nearby_police: list[dict[str, Any]] | None = None,
    active_objectives: list[dict[str, Any]] | None = None,
    objective_text: str | None = None,
    collected_item_ids: list[str] | None = None,
    collection_status: str | None = None,
) -> dict[str, Any]:
    player_status: dict[str, Any] = {
        "hp": hp,
        "max_hp": max_hp,
        "armor": armor,
        "wanted_level": wanted_level,
        "vehicle": vehicle,
        "is_dead": False,
        "in_police_sight": in_police_sight,
        "stars_flashing": stars_flashing,
        "any_tyre_burst": any_tyre_burst,
        "tyres_burst_count": tyres_burst_count,
        "burst_wheel_ids": list(burst_wheel_ids or []),
        "is_vehicle_on_fire": False,
        "is_vehicle_upside_down": False,
    }
    if engine_health is not None:
        player_status["engine_health"] = engine_health
    raw: dict[str, Any] = {
        "timestamp": int(time.time() * 1000),
        "transport": "http_push",
        "source_session": session_id,
        "protagonist": protagonist,
        "is_mission_active": is_mission,
        "active_mission_script": script,
        "is_cutscene_active": False,
        "is_player_control_on": True,
        "interior_id": interior_id,
        "chapter": chapter,
        "location": {
            "x": x,
            "y": y,
            "z": z,
            "heading": heading,
            "speed_mps": speed_mps,
            "zone_code": zone_code,
            "zone_name": zone_name,
            "street_name": street_name,
        },
        "player_status": player_status,
        "nearby_police": list(nearby_police or []),
        "active_objectives": list(active_objectives or []),
    }
    if objective_text is not None:
        raw["objective_text"] = objective_text
    if collected_item_ids is not None:
        raw["collected_item_ids"] = list(collected_item_ids)
    if collection_status is not None:
        raw["collection_status"] = collection_status
    return raw


def build_demo_acts() -> dict[str, ReplayAct]:
    """Build the four GTA V Story Mode replay acts using verified world coordinates."""
    # Keep narration out of objective_text. Unmatched live text takes precedence
    # over the local stage inferred from position, vehicle and interior here.
    s_comp = uuid4().hex
    complications = ReplayAct(
        act_id="complications",
        title="第 1 幕 · 《节外生枝》潜行入屋",
        summary="展示 L1 金牌防剧透 -> L2 思路 -> L3 精准 3D 方位自动推进",
        steps=(
            ReplayStep(
                label="车道门外 · 准备翻矮墙",
                narration="刚到麦克家门外：可按 Num 2 看金牌要求，按 Alt+G 逐层展开 L1→L2→L3",
                raw_frame=_make_raw(
                    session_id=s_comp,
                    protagonist="Franklin",
                    script="armenian3",
                    is_mission=True,
                    zone_code="ROCKF",
                    zone_name="罗克福德山",
                    street_name="波托拉大道",
                    x=-841.2,
                    y=160.2,
                    z=67.2,
                    heading=305.0,
                ),
            ),
            ReplayStep(
                label="进院潜行 · 靠近巡逻园丁（金牌）",
                narration="已翻入前院：导航自动切换到园丁位置，提示按 Ctrl 潜行无声击昏拿金牌",
                raw_frame=_make_raw(
                    session_id=s_comp,
                    protagonist="Franklin",
                    script="armenian3",
                    is_mission=True,
                    zone_code="ROCKF",
                    zone_name="罗克福德山",
                    street_name="波托拉大道",
                    x=-836.0,
                    y=181.2,
                    z=70.8,
                    heading=352.0,
                ),
            ),
            ReplayStep(
                label="绕过园丁 · 前往园丁皮卡",
                narration="园丁阶段完成：3D 导航自动切到侧院园丁皮卡，提示爬车顶登低屋檐",
                raw_frame=_make_raw(
                    session_id=s_comp,
                    protagonist="Franklin",
                    script="armenian3",
                    is_mission=True,
                    zone_code="ROCKF",
                    zone_name="罗克福德山",
                    street_name="波托拉大道",
                    x=-812.0,
                    y=170.5,
                    z=70.6,
                    heading=245.0,
                ),
            ),
            ReplayStep(
                label="登上低屋檐 · 对准二楼敞开浴室窗",
                narration="已上低屋檐：箭头指向二楼敞开的浴室窗，不剧透后续车库剧情",
                raw_frame=_make_raw(
                    session_id=s_comp,
                    protagonist="Franklin",
                    script="armenian3",
                    is_mission=True,
                    zone_code="ROCKF",
                    zone_name="罗克福德山",
                    street_name="波托拉大道",
                    x=-801.9,
                    y=166.3,
                    z=74.2,
                    heading=32.0,
                ),
            ),
            ReplayStep(
                label="潜入室内 · 下楼前往车库内门",
                narration="进入室内后立即识别 interior_id，切换为下楼进车库拿吉米越野车",
                raw_frame=_make_raw(
                    session_id=s_comp,
                    protagonist="Franklin",
                    script="armenian3",
                    is_mission=True,
                    zone_code="ROCKF",
                    zone_name="罗克福德山",
                    street_name="波托拉大道",
                    x=-804.6,
                    y=173.4,
                    z=76.2,
                    heading=12.0,
                    interior_id=166657,
                ),
            ),
        ),
    )

    s_jewel = uuid4().hex
    jewelry = ReplayAct(
        act_id="jewelry",
        title="第 2 幕 · 《侦察珠宝店》一拍三金牌机位",
        summary="展示游戏原本不提示的店内金牌拍摄站位与工地上屋顶指引",
        steps=(
            ReplayStep(
                label="进入珠宝店 · 走向金牌一拍三机位",
                narration="进入范吉利科珠宝店：引路人直接导航到中后部金牌站位",
                raw_frame=_make_raw(
                    session_id=s_jewel,
                    protagonist="Michael",
                    script="jewelry_setup1",
                    is_mission=True,
                    zone_code="ROCKF",
                    zone_name="罗克福德山",
                    street_name="波托拉大道",
                    x=-629.5,
                    y=-234.5,
                    z=38.05,
                    heading=315.0,
                    interior_id=197121,
                    objective_text="拍下珠宝店安全设施",
                ),
            ),
            ReplayStep(
                label="到达最佳机位 · 一张拍齐三处安保",
                narration="站到位后箭头切向北侧墙角，提示同框拍齐键盘+摄像头+通风口",
                raw_frame=_make_raw(
                    session_id=s_jewel,
                    protagonist="Michael",
                    script="jewelry_setup1",
                    is_mission=True,
                    zone_code="ROCKF",
                    zone_name="罗克福德山",
                    street_name="波托拉大道",
                    x=-623.8,
                    y=-231.2,
                    z=38.05,
                    heading=340.0,
                    interior_id=197121,
                    objective_text="拍下珠宝店安全设施",
                ),
            ),
            ReplayStep(
                label="离开珠宝店 · 找对面工地楼梯",
                narration="出店后自动切换至对面工地黄色楼梯入口，方便上屋顶拍通风口",
                raw_frame=_make_raw(
                    session_id=s_jewel,
                    protagonist="Michael",
                    script="jewelry_setup1",
                    is_mission=True,
                    zone_code="ROCKF",
                    zone_name="罗克福德山",
                    street_name="波托拉大道",
                    x=-604.0,
                    y=-281.0,
                    z=39.2,
                    heading=215.0,
                    interior_id=0,
                    objective_text="到屋顶寻找通风口",
                ),
            ),
            ReplayStep(
                label="抵达天台机位 · 俯拍屋顶通风口",
                narration="登上天台后对准对面屋顶灰色空调通风口完成拍摄",
                raw_frame=_make_raw(
                    session_id=s_jewel,
                    protagonist="Michael",
                    script="jewelry_setup1",
                    is_mission=True,
                    zone_code="ROCKF",
                    zone_name="罗克福德山",
                    street_name="波托拉大道",
                    x=-625.5,
                    y=-217.2,
                    z=58.43,
                    heading=165.0,
                    interior_id=0,
                    objective_text="拍摄屋顶空调通风口",
                ),
            ),
        ),
    )

    s_evade = uuid4().hex
    evasion = ReplayAct(
        act_id="evasion",
        title="第 3 幕 · 3 星通缉实时消星副驾",
        summary="展示红警换肤、58 掩蔽点动态指路、爆胎车损决策与脱警闪星状态机",
        steps=(
            ReplayStep(
                label="3 星被追击 · 首选+备选避险点指路",
                narration="3 星被警车和直升机目击：HUD 自动切红警主题，指向最近地铁下沉入口并附备选点",
                raw_frame=_make_raw(
                    session_id=s_evade,
                    protagonist="Franklin",
                    script="freeroam",
                    is_mission=False,
                    zone_code="LOSPUER",
                    zone_name="洛波塔",
                    street_name="拉普埃尔塔高速",
                    x=-615.0,
                    y=-1625.0,
                    z=22.0,
                    heading=145.0,
                    wanted_level=3,
                    vehicle="Buffalo (HP: 880/1000)",
                    speed_mps=23.5,
                    in_police_sight=True,
                    stars_flashing=False,
                    engine_health=860.0,
                    nearby_police=[
                        {"type": "cruiser", "x": -580.0, "y": -1590.0, "z": 22.0, "dist": 49.5, "in_sight": True},
                        {"type": "helicopter", "x": -600.0, "y": -1610.0, "z": 78.0, "dist": 60.0, "in_sight": True},
                    ],
                ),
            ),
            ReplayStep(
                label="双胎爆裂+车损危急 · 实时切换撤离策略",
                narration="车辆爆胎且发动机濒毁：状态机升级为高危，提示减速靠掩体准备换车或钻巷",
                raw_frame=_make_raw(
                    session_id=s_evade,
                    protagonist="Franklin",
                    script="freeroam",
                    is_mission=False,
                    zone_code="LOSPUER",
                    zone_name="洛波塔",
                    street_name="拉普埃尔塔高速",
                    x=-652.0,
                    y=-1674.0,
                    z=16.5,
                    heading=150.0,
                    wanted_level=3,
                    vehicle="Buffalo (HP: 210/1000)",
                    speed_mps=13.0,
                    in_police_sight=True,
                    stars_flashing=False,
                    any_tyre_burst=True,
                    tyres_burst_count=2,
                    burst_wheel_ids=[0, 4],
                    engine_health=160.0,
                    nearby_police=[
                        {"type": "cruiser", "x": -618.0, "y": -1640.0, "z": 21.0, "dist": 48.0, "in_sight": True},
                    ],
                ),
            ),
            ReplayStep(
                label="进入地铁下沉通道 · 脱离视线闪星倒数",
                narration="钻进掩蔽处后警星转闪烁：状态机进入搜索待机，提示保持不动别回大路",
                raw_frame=_make_raw(
                    session_id=s_evade,
                    protagonist="Franklin",
                    script="freeroam",
                    is_mission=False,
                    zone_code="LOSPUER",
                    zone_name="洛波塔",
                    street_name="地铁通道",
                    x=-678.0,
                    y=-1708.5,
                    z=8.0,
                    heading=160.0,
                    wanted_level=3,
                    vehicle="On Foot",
                    speed_mps=1.2,
                    in_police_sight=False,
                    stars_flashing=True,
                    nearby_police=[],
                ),
            ),
            ReplayStep(
                label="警星归零 · 消星成功恢复自由探索",
                narration="通缉解除：HUD 自动切回富兰克林主题色并恢复常规探索状态",
                raw_frame=_make_raw(
                    session_id=s_evade,
                    protagonist="Franklin",
                    script="freeroam",
                    is_mission=False,
                    zone_code="LOSPUER",
                    zone_name="洛波塔",
                    street_name="地铁通道",
                    x=-678.7,
                    y=-1709.9,
                    z=7.8,
                    heading=160.0,
                    wanted_level=0,
                    vehicle="On Foot",
                    speed_mps=0.0,
                    in_police_sight=False,
                    stars_flashing=False,
                ),
            ),
        ),
    )

    s_col = uuid4().hex
    collectibles = ReplayAct(
        act_id="collectibles",
        title="第 4 幕 · 戴维斯信件碎片 08（管到最后 5 米）",
        summary="按 Num 2 看 240 点收集列表 -> F9 问「碎片在哪」秒出垃圾箱藏点 -> 拾取自动消点",
        steps=(
            ReplayStep(
                label="接近戴维斯商场 · 距离 08 号碎片约 28m",
                narration="按 Num 2 展开左侧全收集面板：可见「信件碎片 08」排在首位且带实时箭头",
                raw_frame=_make_raw(
                    session_id=s_col,
                    protagonist="Franklin",
                    script="freeroam",
                    is_mission=False,
                    zone_code="DAVIS",
                    zone_name="戴维斯",
                    street_name="戴维斯大道",
                    x=-23.5,
                    y=-1719.0,
                    z=29.2,
                    heading=235.0,
                    collected_item_ids=[],
                    collection_status="complete",
                ),
            ),
            ReplayStep(
                label="到达垃圾箱旁 · 距离约 4.5m（可按 F9 问「碎片在哪」）",
                narration="到点后按 F9 问「碎片在哪」或「多重暗杀怎么买」，体验零延迟本地知识库直答",
                raw_frame=_make_raw(
                    session_id=s_col,
                    protagonist="Franklin",
                    script="freeroam",
                    is_mission=False,
                    zone_code="DAVIS",
                    zone_name="戴维斯",
                    street_name="戴维斯大型商场停车区",
                    x=-3.2,
                    y=-1731.0,
                    z=29.5,
                    heading=225.0,
                    collected_item_ids=[],
                    collection_status="complete",
                ),
            ),
            ReplayStep(
                label="拾取完成 · 08 号碎片自动从列表消失",
                narration="实机拾取回执写入 collected_item_ids 后，面板与问答自动跳过已收集点位",
                raw_frame=_make_raw(
                    session_id=s_col,
                    protagonist="Franklin",
                    script="freeroam",
                    is_mission=False,
                    zone_code="DAVIS",
                    zone_name="戴维斯",
                    street_name="戴维斯大型商场停车区",
                    x=0.1,
                    y=-1734.0,
                    z=30.6,
                    heading=220.0,
                    collected_item_ids=["letter_scrap_08"],
                    collection_status="complete",
                ),
            ),
        ),
    )

    return {
        act.act_id: act
        for act in (complications, jewelry, evasion, collectibles)
    }


ACT_ORDER: tuple[str, ...] = ("complications", "jewelry", "evasion", "collectibles")


class Gta5DemoLlmClient:
    """Offline GTA V-aware LLM/VLM simulator for reliable zero-network demos."""

    def __init__(self, delay_sec: float = 0.35) -> None:
        self.delay_sec = delay_sec
        self.calls: list[list[dict[str, Any]]] = []

    @property
    def is_configured(self) -> bool:
        return True

    async def chat(self, messages: list[dict[str, Any]], **_kwargs: Any) -> LlmResponse:
        self.calls.append(messages)
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)

        sys_text = str(messages[0].get("content") or "") if messages else ""
        user_text = str(messages[-1].get("content") or "") if messages else ""
        is_bundle = "ALL THREE progressive hint tiers" in sys_text

        if "节外生枝" in user_text or "armenian3" in user_text:
            payload: dict[str, Any] = (
                {
                    "direction_deg": None,
                    "missables": ["金牌要求：潜行无声击昏园丁，并在 5 分钟内完成任务"],
                    "direction": {
                        "title": "节外生枝 · 潜行入屋方向",
                        "body": "先从车道旁矮墙翻入前院，沿着院子与车库寻找可攀爬上二楼的物件。",
                    },
                    "approach": {
                        "title": "园丁皮卡与二楼窗思路",
                        "body": "按 Left Ctrl 潜行绕开视线并击昏草坪园丁拿金牌，再踩侧院园丁皮卡车顶登上低屋檐找敞开浴室窗。",
                    },
                    "walkthrough": {
                        "title": "节外生枝 · 入屋分步操作",
                        "body": "1. 翻过车道旁矮墙后按 Left Ctrl 潜行，先从背后无声击昏园丁。\n2. 绕到侧院园丁皮卡旁爬上车顶，顺低屋檐走到二楼敞开浴室窗翻入。\n3. 进屋保持潜行下楼进车库开走吉米的黄色越野车。",
                        "source_ref": "https://www.powerpyx.com/gta-v-complications-gold-medal-walkthrough/",
                    },
                }
                if is_bundle
                else {
                    "title": "画面分析 · 借皮卡上低屋檐",
                    "body": "已结合当前位置与画面确认：绕过草坪园丁后，直接攀上侧院园丁皮卡车顶，再顺低屋檐从二楼敞开的浴室窗翻入室内。",
                    "direction_deg": None,
                    "need_screen": False,
                    "missables": ["金牌提醒：进入住宅前先从背后无声放倒园丁"],
                }
            )
        elif "珠宝店" in user_text or "jewelry_setup1" in user_text:
            payload = (
                {
                    "direction_deg": None,
                    "missables": ["金牌要求：单张照片同时拍齐警报键盘、摄像头和通风口"],
                    "direction": {
                        "title": "侦察珠宝店 · 机位方向",
                        "body": "进店后先往中后部走，寻找能同时看到安保设施的角度。",
                    },
                    "approach": {
                        "title": "金牌一拍三与屋顶路线",
                        "body": "站在店内中后部朝北侧墙角取景一次拍齐三处安防；出店后走对面工地黄色楼梯登天台拍空调通风口。",
                    },
                    "walkthrough": {
                        "title": "侦察珠宝店 · 分步指引",
                        "body": "1. 站到店内中后部，一帧收入警报键盘、摄像头与天花板通风口。\n2. 出店过马路走工地楼梯登顶，拍下对面屋顶灰色矩形通风口。\n3. 驾车返回制衣厂，推荐选「智取(Smart)」路线。",
                        "source_ref": "https://www.powerpyx.com/gta-v-casing-the-jewel-store-gold-medal-walkthrough/",
                    },
                }
                if is_bundle
                else {
                    "title": "画面分析 · 珠宝店安防取景",
                    "body": "当前位于侦察珠宝店场景：保持在中后部站位将警报键盘、上方摄像头和通风口收入同一画面，可一次拿齐拍照金牌。",
                    "direction_deg": None,
                    "need_screen": False,
                    "missables": ["完成后记得去对面工地登顶拍屋顶通风口"],
                }
            )
        elif "3星" in user_text or "通缉" in user_text or "evasion" in user_text or "爆胎" in user_text:
            payload = (
                {
                    "direction_deg": None,
                    "missables": [],
                    "direction": {
                        "title": "3 星通缉 · 脱离视线优先",
                        "body": "立即离开主干道，优先借地下地铁入口或高架遮顶切断直升机视线。",
                    },
                    "approach": {
                        "title": "爆胎与遮顶脱警思路",
                        "body": "车辆已爆胎受损严重，切勿在开阔路硬飙；靠向最近地铁下沉通道，脱离目击后再停车或步行钻入深处。",
                    },
                    "walkthrough": {
                        "title": "3 星消星分步建议",
                        "body": "1. 沿 HUD 红色箭头冲向拉普埃尔塔地铁下沉入口，优先挡住空中直升机视野。\n2. 车损危急时在入口掩体处减速弃车，步行深入轨道盲区。\n3. 等待警星转闪烁并清零后再安全离开。",
                        "source_ref": "GTA V Wanted Evasion Copilot",
                    },
                }
                if is_bundle
                else {
                    "title": "画面分析 · 爆胎进地铁盲区",
                    "body": "检测到车辆爆胎且有警用直升机追踪：放弃大路缠斗，按箭头直接钻入前方地铁下沉通道遮顶，警星闪烁后原地等待归零。",
                    "direction_deg": None,
                    "need_screen": False,
                    "missables": [],
                }
            )
        else:
            payload = (
                {
                    "direction_deg": None,
                    "missables": ["自由探索可按 Num 2 展开 240 个分章节防剧透收集点"],
                    "direction": {
                        "title": "洛圣都自由探索指引",
                        "body": "附近戴维斯商场区域存在未拾取的信件碎片，可打开收集面板查看实时距离与方向。",
                    },
                    "approach": {
                        "title": "最后 5 米精准搜寻",
                        "body": "按 Num 2 查看最近收藏点，抵达 30 米内按 F9 问「碎片在哪」即可获取精确藏点文字。",
                    },
                    "walkthrough": {
                        "title": "信件碎片 08 收集步骤",
                        "body": "1. 前往戴维斯大型商场停车区。\n2. 找到绿色敞口垃圾箱并翻进箱内，检查垃圾堆表面即可拾取。\n3. 拾取后列表自动消点并更新进度。",
                        "source_ref": "https://gta.fandom.com/wiki/Letter_Scraps",
                    },
                }
                if is_bundle
                else {
                    "title": "引路人 · 实时回应",
                    "body": "已结合当前位置与知识库完成分析：戴维斯大型商场停车区的绿色敞口垃圾箱内藏有信件碎片 08，翻进垃圾箱即可看到。",
                    "direction_deg": None,
                    "need_screen": False,
                    "missables": [],
                }
            )

        return LlmResponse(
            content=json.dumps(payload, ensure_ascii=False),
            model="gta5-demo-offline",
            latency_ms=int(round(self.delay_sec * 1000)),
            prompt_tokens=280,
            completion_tokens=120,
            reasoning_tokens=0,
            total_tokens=400,
        )


class Gta5DemoScreenCapture(ScreenCaptureService):
    """Non-intrusive fake capture so F8 / Num 1 works cleanly without GTA V running."""

    def capture(self, game_id: str, **kwargs: Any) -> CapturedFrame:
        return CapturedFrame(
            ok=True,
            source="game_window",
            width=1280,
            height=720,
            mime_type="image/jpeg",
            image_base64="ZmFrZV9ndGE1X2RlbW9fanBlZw==",
            saved_path=str(self.captures_dir / f"{game_id}_demo_replay.jpg"),
            window_title="Grand Theft Auto V Enhanced (Demo Replay)",
        )


def _pick_free_port(preferred: int = 17896) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if preferred > 0:
            try:
                sock.bind(("127.0.0.1", preferred))
                return int(sock.getsockname()[1])
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class EmbeddedGta5ReplayServer:
    """Runs the real core.server + real Gta5Adapter push pipeline in a background thread."""

    def __init__(
        self,
        *,
        port: int,
        initial_act: str = "complications",
        auto_play: bool = False,
        use_real_llm: bool = False,
        llm_delay_sec: float = 0.35,
    ) -> None:
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self.acts = build_demo_acts()
        self.use_real_llm = use_real_llm
        self.llm: Any = (
            OpenAICompatibleLlmClient(load_llm_config())
            if use_real_llm
            else Gta5DemoLlmClient(delay_sec=llm_delay_sec)
        )
        self.hub = StateHub()

        self._lock = threading.Lock()
        self._act_id = initial_act if initial_act in self.acts else "complications"
        self._step_idx = 0
        self._auto_play = auto_play
        self._step_started = time.monotonic()
        self._tick_count = 0

        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    def current_status(self) -> tuple[ReplayAct, ReplayStep, int]:
        with self._lock:
            act = self.acts[self._act_id]
            idx = min(self._step_idx, len(act.steps) - 1)
            return act, act.steps[idx], idx

    def select_act(self, act_id: str, step_idx: int = 0) -> tuple[ReplayAct, ReplayStep]:
        if act_id not in self.acts:
            raise KeyError(f"Unknown act: {act_id}")
        with self._lock:
            self._act_id = act_id
            act = self.acts[act_id]
            self._step_idx = max(0, min(step_idx, len(act.steps) - 1))
            self._step_started = time.monotonic()
            return act, act.steps[self._step_idx]

    def advance_step(self, *, wrap_acts: bool = True) -> tuple[ReplayAct, ReplayStep, int]:
        with self._lock:
            act = self.acts[self._act_id]
            if self._step_idx + 1 < len(act.steps):
                self._step_idx += 1
            elif wrap_acts:
                next_pos = (ACT_ORDER.index(self._act_id) + 1) % len(ACT_ORDER)
                self._act_id = ACT_ORDER[next_pos]
                act = self.acts[self._act_id]
                self._step_idx = 0
            self._step_started = time.monotonic()
            return act, act.steps[self._step_idx], self._step_idx

    def toggle_auto_play(self) -> bool:
        with self._lock:
            self._auto_play = not self._auto_play
            self._step_started = time.monotonic()
            return self._auto_play

    def _build_live_raw(self) -> dict[str, Any]:
        with self._lock:
            if self._auto_play:
                act_now = self.acts[self._act_id]
                cur_step = act_now.steps[min(self._step_idx, len(act_now.steps) - 1)]
                if time.monotonic() - self._step_started >= cur_step.duration_sec:
                    if self._step_idx + 1 < len(act_now.steps):
                        self._step_idx += 1
                    else:
                        next_pos = (ACT_ORDER.index(self._act_id) + 1) % len(ACT_ORDER)
                        self._act_id = ACT_ORDER[next_pos]
                        self._step_idx = 0
                    self._step_started = time.monotonic()
            act = self.acts[self._act_id]
            step = act.steps[min(self._step_idx, len(act.steps) - 1)]
            tick = self._tick_count
            self._tick_count += 1

        raw = json.loads(json.dumps(step.raw_frame))
        raw["timestamp"] = int(time.time() * 1000)
        # Gentle yaw oscillation (+/- 12 deg) so the live compass visibly responds
        base_hdg = float(raw["location"].get("heading") or 0.0)
        raw["location"]["heading"] = round((base_hdg + math.sin(tick * 0.45) * 12.0) % 360.0, 1)
        return raw

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=6.0):
            raise RuntimeError("Embedded GTA V demo server failed to start in time")

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def _run(self) -> None:
        asyncio.run(self._async_main())

    async def _async_main(self) -> None:
        knowledge = FileKnowledgeEngine()
        push_adapters = discover_push_adapters(GAMES_DIR)
        capture = Gta5DemoScreenCapture()
        agent = LlmGuideAgent(
            knowledge_engine=knowledge,
            llm_client=self.llm,
            screen_capture=capture,
            adapters=push_adapters,
        )
        app = create_app(hub=self.hub, guide_agent=agent, screen_capture=capture)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", self.port)
        await site.start()
        try:
            async with aiohttp.ClientSession() as session:
                await session.post(
                    f"{self.base_url}/api/v1/telemetry",
                    json={"adapter_game_id": "gta5", "raw": self._build_live_raw()},
                )
                self._ready.set()
                while not self._stop.is_set():
                    await asyncio.sleep(0.35)
                    try:
                        await session.post(
                            f"{self.base_url}/api/v1/telemetry",
                            json={"adapter_game_id": "gta5", "raw": self._build_live_raw()},
                        )
                    except Exception:
                        pass
        finally:
            await runner.cleanup()


def _wait_for(app: Any, predicate: Any, timeout_sec: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.05)
    app.processEvents()
    return bool(predicate())


def run_self_test() -> int:
    """Headless offscreen end-to-end verification across all four GTA V demo acts."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    port = _pick_free_port(0)
    server = EmbeddedGta5ReplayServer(port=port, initial_act="complications", auto_play=False, llm_delay_sec=0.1)
    server.start()

    with tempfile.TemporaryDirectory() as tmpdir:
        controller = HudAppController(
            app=app,
            server_url=server.base_url,
            initial_game_id="gta5",
            hotkeys_path=Path(tmpdir) / "hotkeys.json",
            pinned=True,
        )
        controller.start_background_ws()
        try:
            # Act 1: Complications (armenian3) -> L1 gold -> L2 approach -> L3 nav
            assert _wait_for(
                app,
                lambda: controller._latest_frame is not None
                and (controller._latest_frame.extensions or {}).get("mission_key") == "armenian3",
            ), "Act 1 telemetry did not arrive"
            ext = controller._latest_frame.extensions
            assert ext["stage_confidence"] == "confirmed" and not ext["guide_objective_pending"]
            assert ext["guide_tier_sticky"] and ext["guidance_l1_gold"]
            controller._handle_hotkey_action("progressive_guide")
            app.processEvents()
            assert controller.hud.isVisible()
            assert controller._cached_tier_idx == 0 and controller._cached_bundle["lock_local"]
            assert not controller._request_in_flight
            assert "金牌" in controller.hud._title_label.text() or "节外生枝" in controller.hud._title_label.text()
            controller._handle_hotkey_action("progressive_guide")
            app.processEvents()
            assert controller._cached_tier_idx == 1
            controller._handle_hotkey_action("progressive_guide")
            app.processEvents()
            assert controller._cached_tier_idx == 2

            # Advance through yard -> roof window and confirm precision landmark updates
            server.select_act("complications", step_idx=3)
            assert _wait_for(
                app,
                lambda: "浴室窗" in str(((controller._latest_frame.extensions or {}).get("hud_objective_nav") or {}).get("label") or ""),
            ), "Act 1 did not advance to bathroom window landmark"
            assert len(server.llm.calls) == 0, "Act 1 must use local guidance without LLM/VLM calls"

            # Act 2: Casing the Jewel Store (jewelry_setup1) -> one-shot gold vantage
            server.select_act("jewelry", step_idx=0)
            assert _wait_for(
                app,
                lambda: (controller._latest_frame.extensions or {}).get("mission_key") == "jewelry_setup1"
                and "一拍三" in str(((controller._latest_frame.extensions or {}).get("hud_objective_nav") or {}).get("label") or ""),
            ), "Act 2 did not load jewelry one-shot landmark"

            # Act 3: 3-star evasion -> wanted accent + shelter recommendation -> cleared
            server.select_act("evasion", step_idx=0)
            assert _wait_for(
                app,
                lambda: (controller._latest_frame.extensions or {}).get("wanted_level") == 3
                and (controller._latest_frame.extensions or {}).get("hud_accent_key") == "wanted",
            ), "Act 3 did not activate 3-star wanted evasion"
            server.select_act("evasion", step_idx=3)
            assert _wait_for(
                app,
                lambda: (controller._latest_frame.extensions or {}).get("wanted_level") == 0,
            ), "Act 3 did not clear wanted level"

            # Act 4: Collectibles (letter_scrap_08) -> local QA hit -> pickup removes item
            server.select_act("collectibles", step_idx=1)
            assert _wait_for(
                app,
                lambda: controller._latest_frame is not None
                and (controller._latest_frame.region.zone_id == "DAVIS")
                and not (controller._latest_frame.extensions or {}).get("collected_item_ids"),
            ), "Act 4 did not enter Davis collectibles scene"

            # Verify real local QA endpoints (scrap location + Lester stocks)
            async def _check_qa() -> tuple[dict[str, Any], dict[str, Any]]:
                async with aiohttp.ClientSession() as http:
                    async with http.post(
                        f"{server.base_url}/api/v1/guide/ask",
                        json={"game_id": "gta5", "question": "碎片在哪", "screen_mode": "never"},
                    ) as r1:
                        scrap_ans = await r1.json()
                    async with http.post(
                        f"{server.base_url}/api/v1/guide/ask",
                        json={"game_id": "gta5", "question": "多重暗杀怎么买", "screen_mode": "never"},
                    ) as r2:
                        stock_ans = await r2.json()
                    return scrap_ans, stock_ans

            scrap_ans, stock_ans = asyncio.run(_check_qa())
            scrap_body = ((scrap_ans.get("hud_hint") or {}).get("body") or "")
            stock_body = ((stock_ans.get("hud_hint") or {}).get("body") or "")
            assert "垃圾箱" in scrap_body, f"Expected scrap 08 dumpster hint, got {scrap_ans}"
            assert "DEB" in stock_body and "RWC" in stock_body, (
                f"Expected DEB/RWC stock hint, got {stock_ans}"
            )

            # Pickup removes letter_scrap_08 from collectibles snapshot
            snap_before = controller._compute_collectibles_snapshot()
            assert snap_before is not None and snap_before.items and snap_before.items[0].item_id == "letter_scrap_08"
            server.select_act("collectibles", step_idx=2)
            assert _wait_for(
                app,
                lambda: "letter_scrap_08" in ((controller._latest_frame.extensions or {}).get("collected_item_ids") or []),
            ), "Act 4 pickup update did not arrive"
            snap_after = controller._compute_collectibles_snapshot()
            assert snap_after is not None
            assert "letter_scrap_08" not in {item.item_id for item in snap_after.items}

            print(
                f"GTA V offline demo replay self-test passed (4 acts verified, server={server.base_url}).",
                flush=True,
            )
            return 0
        finally:
            controller.shutdown()
            server.stop()


def _print_banner(server: EmbeddedGta5ReplayServer, bindings: Any) -> None:
    act, step, idx = server.current_status()
    print("\n" + "=" * 72, flush=True)
    print(f"引路人 · GTA V 无游戏交互回放 Demo 已启动 ({server.base_url})", flush=True)
    print(f"当前场景: {act.title} [{idx + 1}/{len(act.steps)}] {step.label}", flush=True)
    print(f"讲解提示: {step.narration}", flush=True)
    print("-" * 72, flush=True)
    print(
        f"HUD 热键: {bindings.progressive_guide}=L1→L2→L3 | "
        f"Num 2=任务简报/全收集 | Num 1/F8=画面分析 | "
        f"{bindings.voice_assistant}=按住语音 | {bindings.fade_hint}=收起 | {bindings.toggle_always_on}=开关常显",
        flush=True,
    )
    print("终端切幕: [1]节外生枝  [2]侦察珠宝店  [3]3星消星  [4]碎片08  [n]下一步  [a]自动轮播  [q]退出", flush=True)
    print("=" * 72, flush=True)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="GTA V 无游戏依赖交互式引路人回放 Demo")
    parser.add_argument(
        "--scene",
        default="complications",
        choices=("complications", "jewelry", "evasion", "collectibles", "all"),
        help="初始场景（all 等同从第 1 幕起自动轮播全部 4 幕）",
    )
    parser.add_argument("--auto-play", action="store_true", help="自动按节奏推进所有步骤与场景")
    parser.add_argument("--port", type=int, default=17896, help="内嵌服务端口")
    parser.add_argument("--use-real-llm", action="store_true", help="使用 .env 里的真实模型而非离线模拟回复")
    parser.add_argument("--include-in-capture", action="store_true", help="仅用于 OBS 录屏演示：允许系统截图与录屏捕获浮窗（默认关闭）")
    parser.add_argument("--exclude-from-capture", action="store_true", help="从录屏/截图中隐藏浮窗（默认已开启）")
    parser.add_argument("--self-test", action="store_true", help="无头自动化验证 4 幕回放并退出")
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    import core.hud_overlay as hud_mod

    hud_mod._INCLUDE_HUD_IN_CAPTURE = bool(args.include_in_capture) and not bool(args.exclude_from_capture)

    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication

    initial_act = "complications" if args.scene == "all" else args.scene
    auto_play = args.auto_play or args.scene == "all"
    port = _pick_free_port(args.port)
    server = EmbeddedGta5ReplayServer(
        port=port,
        initial_act=initial_act,
        auto_play=auto_play,
        use_real_llm=args.use_real_llm,
    )
    server.start()

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    controller = HudAppController(
        app=app,
        server_url=server.base_url,
        initial_game_id="gta5",
        pinned=True,
    )
    controller.start_background_ws()
    bindings = load_hotkey_bindings()
    _print_banner(server, bindings)

    QTimer.singleShot(800, lambda: controller._handle_hotkey_action("progressive_guide"))

    def _stdin_loop() -> None:
        act_keys = {"1": "complications", "2": "jewelry", "3": "evasion", "4": "collectibles"}
        while not server._stop.is_set():
            try:
                cmd = input("Demo 指令 [1-4/n/a/q]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                break
            if cmd == "q":
                QTimer.singleShot(0, controller.shutdown)
                break
            if cmd in act_keys:
                act, step = server.select_act(act_keys[cmd], 0)
                print(f"\n>>> 切换至 {act.title} | [1/{len(act.steps)}] {step.label}\n    {step.narration}", flush=True)
            elif cmd in ("n", "next", ""):
                act, step, idx = server.advance_step(wrap_acts=True)
                print(f"\n>>> 推进至 {act.title} | [{idx + 1}/{len(act.steps)}] {step.label}\n    {step.narration}", flush=True)
            elif cmd in ("a", "auto", "p"):
                enabled = server.toggle_auto_play()
                print(f"\n>>> 自动轮播已{'开启' if enabled else '暂停'}", flush=True)
            else:
                print("可用指令: 1(节外生枝) 2(侦察珠宝店) 3(3星消星) 4(碎片08) n(下一步) a(自动轮播) q(退出)", flush=True)

    threading.Thread(target=_stdin_loop, daemon=True).start()

    def _sigint(_signum: int, _frame: Any) -> None:
        controller.shutdown()

    signal.signal(signal.SIGINT, _sigint)
    signal.signal(signal.SIGTERM, _sigint)
    sig_pump = QTimer()
    sig_pump.start(250)
    sig_pump.timeout.connect(lambda: None)

    try:
        return app.exec()
    finally:
        server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
