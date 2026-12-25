"""Stage-aware GTA V mission guidance & unified mission-evasion coordinator (std-lib only)."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
import time
from typing import Any, Literal

from .evasion_copilot import (
    EvasionGuidance,
    EvasionTracker,
    MissionEvasionConstraints,
    _clean_protagonist,
    load_evasion_spots,
    normalize_telemetry,
)
from .rag_retriever import (
    ASSASSINATION_KEYS, ENDING_KEYS, get_tactical_context, mission_brief, mission_cards,
    normalize_mission_name, random_events, resolve_catalog_key, story_knowledge,
)


MissionPhase = Literal[
    "mission_prep",
    "travel_to_target",
    "on_foot_approach",
    "driving_or_chase",
    "combat",
    "interaction_or_special",
    "escape_scene",
    "lose_wanted",
    "wait_cutscene_or_ally",
    "stage_complete",
    "failure_or_retry",
    "freeroam",
]

MISSION_PHASE_LABELS: dict[str, str] = {
    "mission_prep": "任务准备",
    "travel_to_target": "前往目标",
    "on_foot_approach": "步行接近",
    "driving_or_chase": "驾驶或追车",
    "combat": "战斗",
    "interaction_or_special": "交互和特殊操作",
    "escape_scene": "逃离现场",
    "lose_wanted": "摆脱通缉",
    "wait_cutscene_or_ally": "等待剧情或队友",
    "stage_complete": "阶段完成",
    "failure_or_retry": "失败与重试",
    "freeroam": "自由探索",
}

HintLevel = Literal["direction", "approach", "walkthrough"]

# Missions whose active vehicle is mission-critical (unless fire/flip forces emergency bail)
VEHICLE_PRESERVE_MISSIONS: dict[str, str] = {
    "prologue1": "序章逃亡阶段离开逃亡车超过 10 秒会直接任务失败",
    "armenian1": "回收指定跑车任务，不能随意弃车换车",
    "armenian2": "需取回或骑乘目标绿色摩托车，避免抛弃目标载具",
    "father_son": "追赶游艇救吉米需保持载具配合（避免遗弃阿曼达车/富兰克林车）",
    "trash_truck": "筹备垃圾车任务，必须开回指定垃圾车",
    "tow_truck": "筹备拖车任务，必须驾驶指定拖车前往",
    "gauntlet": "大干一票前置，必须保留改装后的铁腕跑车",
    "pulling_another_favor": "拖车任务需驾驶拖车牵引目标车辆",
    "pulling_favors_again": "拖车任务需驾驶拖车牵引目标车辆",
    "still_pulling_favors": "拖车任务需驾驶拖车牵引目标车辆",
    "pulling_one_last_favor": "拖车任务需驾驶拖车牵引目标车辆",
    "caida_libre": "追踪坠落飞机时需依赖越野摩托跟进",
}


@dataclass
class StageGuidance:
    mission_key: str
    mission_title: str
    phase: MissionPhase
    phase_label: str
    stage_confidence: Literal["confirmed", "pending_confirmation"]
    substage_label: str
    current_goal: str
    next_action: str
    why: str
    operation_needed: str
    completion_check: str
    avoid: list[str] = field(default_factory=list)
    reassess_when: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    uncertainties: list[str] = field(default_factory=list)
    constraints: MissionEvasionConstraints = field(default_factory=MissionEvasionConstraints)
    source_ref: str | None = None
    coverage_tier: str = "missing_data"
    knowledge_gap: bool = True
    reset_occurred: bool = False
    stage_id: str | None = None
    briefing: str = ""
    chapter: int | None = None
    stage_detail: str = ""
    reminder: str | None = None


@dataclass
class CoordinatedGuidance:
    mission: StageGuidance
    evasion: EvasionGuidance
    primary_source: Literal["mission", "evasion", "hybrid_urgent"]
    primary_action: str
    l1_text: str
    l2_text: str
    l3_text: str
    hud_title: str
    avoid_actions: list[str]
    reassess_triggers: list[str]
    evidence: list[str]
    uncertainties: list[str]
    reset_reason: str | None = None


def _pick_primary_objective(objectives: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not objectives:
        return None
    for role in ("Destination_Route", "Enemy_Target", "Vehicle_Or_Item_Target", "Ally_Target"):
        for obj in objectives:
            if isinstance(obj, dict) and obj.get("role") == role:
                return obj
    return objectives[0] if isinstance(objectives[0], dict) else None


def _classify_mission_vehicle_constraint(catalog_key: str | None, objectives: list[dict[str, Any]]) -> MissionEvasionConstraints:
    if catalog_key and catalog_key in VEHICLE_PRESERVE_MISSIONS:
        return MissionEvasionConstraints(
            preserve_vehicle=True,
            preserve_vehicle_reason=VEHICLE_PRESERVE_MISSIONS[catalog_key],
        )
    has_vehicle_obj = any(
        isinstance(o, dict) and o.get("role") == "Vehicle_Or_Item_Target" for o in objectives
    )
    if has_vehicle_obj:
        return MissionEvasionConstraints(
            preserve_vehicle=True,
            preserve_vehicle_reason="当前存在绿色载具/物品任务标记，请先确认是否为必须保留的任务载具",
        )
    return MissionEvasionConstraints()


def _infer_prologue_stage(
    norm: Any,
    objectives: list[dict[str, Any]],
    player_correction: str,
    visual_hint: str,
) -> tuple[MissionPhase, Literal["confirmed", "pending_confirmation"], str, dict[str, Any]]:
    combined_cue = f"{player_correction} {visual_hint}".lower()
    if any(k in combined_cue for k in ("人质", "壁橱", "closet", "hostage", "瞄准")):
        return (
            "interaction_or_special",
            "confirmed",
            "序章 · 驱赶人质",
            {
                "goal": "将人质赶入储藏室而不伤及任何平民",
                "action": "用武器瞄准站着的人质使其走入锁定房间，切勿开枪击杀人质。",
                "why": "击毙任何一名人质会直接导致序章任务失败。",
                "op": "仅右键瞄准人质（勿开火），等待全部进屋后自动恢复自由移动。",
                "done": "人质全部进入房间，崔佛提示准备引爆炸药。",
                "avoid": ["对人质扣动扳机", "长时间远离队友区域"],
                "reassess": ["界面提示掏出手机拨打 Detonate 时"],
            },
        )
    if any(k in combined_cue for k in ("手机", "引爆", "detonate", "phone", "炸药", "金库")):
        return (
            "interaction_or_special",
            "confirmed",
            "序章 · 引爆金库",
            {
                "goal": "用手机引爆金库炸药并收集现金",
                "action": "掏出手机打开联系人选择「Detonate」引爆炸药，随后进金库拾取现金。",
                "why": "序章必须通过手机联系人引爆才能炸开金库门。",
                "op": "按画面提示方向键上打开手机 → 联系人 → Detonate。",
                "done": "播放炸开金库门的过场动画并进入金库内部。",
                "avoid": ["在走廊里盲目乱转不打开手机"],
                "reassess": ["控制权切至被挟持动画后需改用崔佛爆头解救麦克"],
            },
        )
    if any(k in combined_cue for k in ("挟持", "保安", "guard", "爆头", "headshot", "切换崔佛")):
        return (
            "combat",
            "confirmed",
            "序章 · 击毙挟持保安",
            {
                "goal": "切换崔佛爆头击毙挟持麦克的保安",
                "action": "稳住准星瞄准保安头部单发射击解救麦克，切勿打中麦克或拖延过久。",
                "why": "击中非头部位置或延迟过久都会导致麦克死亡并任务失败。",
                "op": "右键精确瞄准保安露出头部，单发点射。",
                "done": "保安倒地，麦克获救并继续向卷帘门推进。",
                "avoid": ["扫射或误伤麦克", "未瞄准头部就仓促开枪"],
                "reassess": ["进入大门爆破掩体与室外警匪交战阶段"],
            },
        )

    has_enemy = any(isinstance(o, dict) and o.get("role") == "Enemy_Target" for o in objectives)
    has_route = any(isinstance(o, dict) and o.get("role") == "Destination_Route" for o in objectives)

    if norm.in_vehicle is True:
        return (
            "driving_or_chase",
            "confirmed",
            "序章 · 驾车沿指定路线撤离",
            {
                "goal": "驾驶逃亡车辆沿小地图黄色 GPS 路线前往接应点",
                "action": "保持在道路上紧跟小地图导航线前进，不要下车也不要偏离路线。",
                "why": "序章驾车段离开车辆超过 10 秒或偏离路线会立即任务失败，通缉属剧情推进而非自由消星。",
                "op": "紧跟小地图黄线行驶，过路障前注意避让迎面警车。",
                "done": "行驶至铁路道口附近触发火车撞击过场动画。",
                "avoid": ["中途下车（10秒即判失败）", "掉头逆行或冲出路线"],
                "reassess": ["触发列车撞车过场并进入最终掩体交火时"],
            },
        )
    if (norm.wanted_level or 0) >= 4 or has_enemy:
        return (
            "combat",
            "confirmed" if (norm.wanted_level or 0) >= 4 else "pending_confirmation",
            "序章 · 掩体突围警匪交火",
            {
                "goal": "依托掩体清除阻挡推进的北扬克顿州警并紧跟队友",
                "action": "利用车辆与墙体掩体优先点掉正面近距警员，随黄色目标与队友向逃亡车方向推进。",
                "why": "序章 5 星为脚本剧情交火，不能原地等待消星，且脱离队友过远会判失败。",
                "op": "优先靠掩体（默认 Q 进掩体）点射，留意麦克/崔佛位置。",
                "done": "突破两波警车封锁并上车坐进驾驶位。",
                "avoid": ["远离布拉德/队友触发“返回队友身边”倒计时", "无掩体站在路中央硬吃火力"],
                "reassess": ["上车进入驾驶状态后", "进入最后谷仓外掩体守卫动画"],
            },
        )
    if has_route:
        return (
            "on_foot_approach",
            "pending_confirmation",
            "序章 · 室内推进（具体子步骤待确认）",
            {
                "goal": "按当前屏幕底部任务提示推进序章室内流程",
                "action": "紧跟画面黄色标记或队友行动；如需精确判断当前处于劫持/金库/爆破哪一步，请按画面提示或识图。",
                "why": "仅凭遥测无法区分序章室内的劫持、手机引爆与拾取现金等子阶段。",
                "op": "查看屏幕底部黄字目标与左上角操作提示（可按 Num 1 / F8 识图确认）。",
                "done": "推进至触发卷帘门开启与警匪交战。",
                "avoid": ["攻击人质或队友", "仅凭攻略顺序跳过当前画面指示"],
                "reassess": ["屏幕底部目标文本更新", "触发 5 星通缉交战或上车"],
            },
        )
    return (
        "mission_prep",
        "pending_confirmation",
        "序章 · 阶段待确认",
        {
            "goal": "确认序章当前所处室内环节或过场状态",
            "action": "查看屏幕底部任务目标文本；若处于过场动画请等待，若已可操作请按 Num 1 / F8 识别画面。",
            "why": "当前缺少具体目标标识，不凭时间流逝猜测进度。",
            "op": "观察屏幕左下/底部提示，或按 F9 直接告诉引路人你正在做什么。",
            "done": "出现明确黄色路径点或进入交火/驾车状态。",
            "avoid": ["在人质房间盲目开枪"],
            "reassess": ["目标标记出现", "玩家补充当前画面进度"],
        },
    )


def _infer_armenian3_stage(
    norm: Any,
    raw_telemetry: dict[str, Any] | None,
    objectives: list[dict[str, Any]],
) -> tuple[MissionPhase, Literal["confirmed", "pending_confirmation"], str, dict[str, Any]] | None:
    raw = raw_telemetry or {}
    has_enemy = any(isinstance(o, dict) and o.get("role") == "Enemy_Target" for o in objectives)
    veh_model = str(raw.get("vehicle_model") or "").upper()
    interior_id = int(raw.get("interior_id") or 0)
    px, py, pz = norm.px, norm.py, norm.pz

    if (
        has_enemy
        and px is not None
        and py is not None
        and math.hypot(px - (-56.13), py - (-1097.60)) <= 55.0
    ):
        return (
            "combat",
            "confirmed",
            "节外生枝 · 近战反击击败西米恩",
            {
                "stage_id": "armenian3:car_and_fight",
                "goal": "在车行内近战击败西米恩并尽量不受伤",
                "action": "按空格闪避西米恩挥拳后立即反击两次，保持无伤拿金牌。",
                "why": "西米恩会先手出拳，先格挡闪避再反击可稳定无伤击倒。",
                "op": "空格键闪避 + 左键/R 近战反击；不要拔枪。",
                "done": "西米恩被击倒触发任务结束过场。",
                "avoid": ["一味狂点攻击被西米恩反击掉血错失金牌"],
                "reassess": ["西米恩倒地或过场动画触发"],
            },
        )

    if norm.in_vehicle is True and veh_model == "BJXL":
        return (
            "driving_or_chase",
            "confirmed",
            "节外生枝 · 驾越野车冲破西米恩车行橱窗",
            {
                "stage_id": "armenian3:car_and_fight",
                "goal": "把吉米的黄色越野车直接撞进西米恩车行橱窗",
                "action": "沿黄线驶回西米恩车行，到店前不要刹车直接撞进展示玻璃。",
                "why": "任务要求开车冲破车行玻璃橱窗以触发后续剧情，停车门外无法推进。",
                "op": "倒出麦克家车库沿黄线直行，对准车行正面落地玻璃加速撞入。",
                "done": "撞碎车行橱窗玻璃进入店内部触发剧情。",
                "avoid": ["进店前犹豫停车不开进玻璃橱窗"],
                "reassess": ["撞破橱窗或开始与西米恩近战"],
            },
        )

    if (
        norm.in_vehicle is False
        and px is not None
        and py is not None
        and pz is not None
        and math.hypot(px - (-813.29), py - 179.30) <= 85.0
    ):
        if interior_id != 0:
            if pz >= 74.8:
                return (
                    "on_foot_approach",
                    "confirmed",
                    "节外生枝 · 二楼潜行下楼进车库",
                    {
                        "stage_id": "armenian3:stealth_house",
                        "goal": "从二楼浴室悄悄下楼前往一楼车库",
                        "action": "保持潜行出浴室，经楼梯下到一楼大厅进入车库内门，避开客厅与厨房人员。",
                        "why": "二楼 hallway 左侧下楼梯即可通往一楼车库走廊，奔跑或碰见家人会立刻惊动失败。",
                        "op": "保持 Ctrl 潜行步态，出浴室右转沿楼梯下行。",
                        "done": "推开一楼走廊尽头的车库内门。",
                        "avoid": ["解除潜行跑步发出声响", "走进客厅或厨房视野区"],
                        "reassess": ["进入车库且高度降至一楼 (z < 74.8m)"],
                    },
                )
            return (
                "on_foot_approach",
                "confirmed",
                "节外生枝 · 潜入车库取黄色越野车",
                {
                    "stage_id": "armenian3:stealth_house",
                    "goal": "经一楼车库内门坐进吉米的黄色越野车",
                    "action": "穿过一楼车库内门，坐进吉米的黄色越野车并倒车离开。",
                    "why": "车库从外部无法打开，只能从室内内门进入。",
                    "op": "靠近黄色越野车按 F 上车，随后挂倒挡冲出车库门。",
                    "done": "坐上黄色越野车并驶出麦克家院子。",
                    "avoid": ["在大厅停留过久被麦克家人发现"],
                    "reassess": ["进入黄色越野车 (BJXL) 驾驶位"],
                },
            )

        if pz >= 73.2:
            return (
                "on_foot_approach",
                "confirmed",
                "节外生枝 · 从二楼浴室窗翻入",
                {
                    "stage_id": "armenian3:stealth_house",
                    "goal": "沿低屋檐从二楼敞开的浴室窗户翻入屋内",
                    "action": "沿低屋檐走到二楼敞开的浴室窗户处直接翻入屋内。",
                    "why": "你已站上园丁皮卡或低屋檐高度，正对着的二楼浴室窗就是唯一潜行入口。",
                    "op": "保持 Ctrl 潜行，面向敞开的窗户按空格翻入（或直接走近触发翻窗）。",
                    "done": "翻进二楼浴室室内，准备下楼。",
                    "avoid": ["从屋檐跌落惊动院内人物"],
                    "reassess": ["进入室内空间后转为下楼进车库"],
                },
            )

        inside_yard = bool(raw.get("_demo_inside_yard"))
        gardener_done = bool(raw.get("_demo_gardener_done"))
        if not inside_yard and not gardener_done:
            return (
                "on_foot_approach",
                "confirmed",
                "节外生枝 · 翻越车道旁矮墙进院",
                {
                    "stage_id": "armenian3:stealth_house",
                    "goal": "从车道旁矮墙/栏杆翻墙进入麦克家院子，落地后立刻按 Ctrl 潜行",
                    "action": "正门与车库门均锁死，可从前院车道旁矮墙翻入；落地立刻按 Ctrl 潜行，先去西侧草坪背后击昏园丁拿金牌，再去侧院找园丁皮卡上屋檐。",
                    "why": "麦克家正门与车库外门无法直接打开，需从前院矮墙翻入再潜行清除园丁视线。",
                    "op": "走到前院车道旁矮墙/栏杆（-837, 165 附近）按空格翻入，进院后立即按 Ctrl 保持潜行。",
                    "done": "翻过前院矮墙进入院内草坪（高度 z >= 70m）。",
                    "avoid": ["在院外绕大门浪费时间", "进院后不按 Ctrl 直接奔跑惊动园丁或保安"],
                    "reassess": ["翻墙落入院内后自动切换为背后击昏园丁指引"],
                },
            )
        if not gardener_done:
            return (
                "on_foot_approach",
                "confirmed",
                "节外生枝 · 潜行背后击昏园丁（金牌）",
                {
                    "stage_id": "armenian3:stealth_house",
                    "goal": "翻墙进院后按 Ctrl 潜行到园丁背后无声击昏（金牌），再去侧院找皮卡",
                    "action": "翻矮墙进院按 Ctrl 潜行，从西侧草坪绕到园丁背后无声击昏完成金牌，再去侧院找蓝色园丁皮卡。",
                    "why": "背后无声击昏园丁可拿到「小憩一会儿」金牌目标，同时清除侧院巡逻视线后再上皮卡翻窗。",
                    "op": "保持 Ctrl 潜行靠近园丁正后方（避开白色视野扇区），接近后按左键或 R 击昏。",
                    "done": "放倒园丁并转向侧院低屋檐旁的园丁皮卡。",
                    "avoid": ["正面走入园丁视野被发现", "在院子里开枪惊动全家导致重来"],
                    "reassess": ["击昏或越过园丁转向侧院皮卡时自动切换"],
                },
            )

        return (
            "on_foot_approach",
            "confirmed",
            "节外生枝 · 潜行找园丁皮卡上屋檐",
            {
                "stage_id": "armenian3:stealth_house",
                "goal": "从侧院园丁皮卡爬上低屋檐，再找二楼浴室窗",
                "action": "已越过园丁，保持潜行绕到侧院低屋檐旁的园丁皮卡，爬上车顶再翻上屋檐。",
                "why": "豪宅大门与车库外门均锁定，必须借园丁皮卡垫脚上二楼屋檐。",
                "op": "靠墙贴近南侧低屋檐旁的蓝色园丁皮卡，按空格爬上车顶再翻上低屋檐。",
                "done": "站上低屋檐（z >= 73.2m）并面向二楼浴室窗。",
                "avoid": ["在院内站立奔跑发出声音", "在院子里直接开枪惊动全家导致任务重来"],
                "reassess": ["爬上皮卡车顶/低屋檐时切换为翻窗指引"],
            },
        )

    return None


def _infer_jewelry_setup1_stage(
    norm: Any,
    raw_telemetry: dict[str, Any] | None,
) -> tuple[MissionPhase, Literal["confirmed", "pending_confirmation"], str, dict[str, Any]] | None:
    raw = raw_telemetry or {}
    px, py, pz = norm.px, norm.py, norm.pz
    if px is None or py is None or pz is None:
        return None
    interior_id = int(raw.get("interior_id") or 0)
    visited_store = bool(raw.get("_demo_jewelry_visited_store"))
    visited_roof = bool(raw.get("_demo_jewelry_visited_roof"))

    if interior_id != 0 and math.hypot(px - (-623.0), py - (-230.0)) <= 25.0:
        dist_spot = math.hypot(px - (-623.80), py - (-231.20))
        if dist_spot > 2.8:
            return (
                "interaction_or_special",
                "confirmed",
                "侦察珠宝店 · 走向店内一拍三机位",
                {
                    "stage_id": "jewelry_setup1:in_store_photos",
                    "goal": "走正门戴眼镜进店，到中后部机位拍齐警报键盘、摄像头和通风口（金牌）",
                    "action": "戴好特制眼镜从正门进店走到中后部，站稳后朝北侧墙角举相机，争取一张照片拍齐三处设施。",
                    "why": "从店内中后部略带俯角拍摄能同时把警报键盘、上方监控摄像头与天花板通风口收入同框，拿金牌最快。",
                    "op": "走到店内中后部位置后按右键开启眼镜拍照；切到 L3 可看精确站位指针。",
                    "done": "抵达店内最佳拍摄机位（距机位 <= 2.8m）。",
                    "avoid": ["在门口就急着瞎拍导致只拍到一处", "忘记把三处目标全纳入镜头框"],
                    "reassess": ["到位后提示对准设施拍照"],
                },
            )
        return (
            "interaction_or_special",
            "confirmed",
            "侦察珠宝店 · 一拍三拍齐安防设施",
            {
                "stage_id": "jewelry_setup1:in_store_photos",
                "goal": "站在店内机位一张拍齐：警报键盘 + 上方摄像头 + 天花板通风口",
                "action": "面向北侧柜台上方墙角，用相机同时框住墙上警报键盘、上方摄像头和天花板通风口，一拍上传给莱斯特。",
                "why": "一张照片同时涵盖三处设施即可直接达成金牌目标，拍完等提示离开商店。",
                "op": "右键启用特制眼镜并略微拉远焦距，把三处安防设施同框拍下；之后按黄标离开店内。",
                "done": "系统确认三处设施已拍全并提示前往屋顶找通风口。",
                "avoid": ["少拍警报键盘或通风口导致金牌失败"],
                "reassess": ["出店内来到对面工地楼梯准备上屋顶"],
            },
        )

    if interior_id == 0 and math.hypot(px - (-615.0), py - (-255.0)) <= 250.0 and ((pz >= 52.5) or (visited_store and not visited_roof)):
        if pz < 52.5:
            return (
                "interaction_or_special",
                "confirmed",
                "侦察珠宝店 · 爬对面工地脚手架上天台",
                {
                    "stage_id": "jewelry_setup1:roof_vent_and_plan",
                    "goal": "到珠宝店斜对面施工通道，沿楼梯与梯子爬至高处天台",
                    "action": "走出珠宝店穿过马路进入斜对面施工通道，顺黄色金属楼梯和墙边工地直梯一路爬上最顶层天台。",
                    "why": "只有在对面更高建筑的顶层天台边缘，才能清晰拍到珠宝店屋顶的空调通风口。",
                    "detail": (
                        "走出珠宝店后按小地图导航穿过马路进入斜对面施工通道，"
                        "顺黄色金属楼梯爬上中层脚手架（40m 平台），再沿墙边直梯爬至顶层天台西北边缘；"
                        "切到 L3 后小地图会标出楼梯入口且右上角指针实时引导。"
                    ),
                    "op": "沿斜对面工地楼梯上至 40m 平台，再转向墙边直梯攀爬到顶层天台（z >= 52.5m）。",
                    "done": "登上施工楼最高层天台（z >= 52.5m）。",
                    "avoid": ["在街边打转找不到斜对面施工楼梯入口"],
                    "reassess": ["登上天台后自动切换为天台拍摄机位与通风口确定朝向"],
                },
            )
        return (
            "interaction_or_special",
            "confirmed",
            "侦察珠宝店 · 天台机位拍屋顶通风口",
            {
                "stage_id": "jewelry_setup1:roof_vent_and_plan",
                "goal": "在天台边缘站位，用相机放大拍下对面珠宝店屋顶的灰色空调通风口",
                "action": "走到天台西北边缘拍摄机位，面向对面珠宝店屋顶举起特制眼镜放大焦距，拍清灰色矩形空调通风口。",
                "why": "拍到屋顶通风井就能确认智取放毒气入口，完成全部外景侦察。",
                "detail": (
                    "顺着天台西北边缘（-625.9, -216.6）站稳，面向正对面较低的珠宝店屋顶（约东南向），"
                    "按 L3 指针朝向举起特制眼镜放大焦距，拍下屋顶中央的灰色矩形空调通风口后原路下楼取车。"
                ),
                "op": "靠近天台西北边缘，按确定朝向举相机放大拍对面屋顶通风口，随后原路下楼取车。",
                "done": "拍完屋顶通风口并上车准备返回莱斯特制衣厂。",
                "avoid": ["不拉近焦距直接拍导致无法识别通风口"],
                "reassess": ["下楼坐上载具返回制衣厂"],
            },
        )

    if visited_roof and norm.in_vehicle is True:
        return (
            "interaction_or_special",
            "confirmed",
            "侦察珠宝店 · 返回制衣厂选方案（推荐智取）",
            {
                "stage_id": "jewelry_setup1:roof_vent_and_plan",
                "goal": "驾车返回莱斯特制衣厂选择劫案方案与同伙",
                "action": "按黄线开回制衣厂与莱斯特碰头，方案建议选「智取(Smart)」，黑客优先配佩奇获取最大收益。",
                "why": "「智取」配合从通风口投放瓦斯且高黑客时间，最稳妥也最容易清扫展柜。",
                "op": "按地图路线开回制衣厂；回厂白板前选定方案、枪手/车手/黑客（佩奇）。",
                "done": "白板选人确认完成，结束《侦察珠宝店》。",
                "avoid": ["盲目选最贵枪手挤压分红比例"],
                "reassess": ["抵达制衣厂触发过场"],
            },
        )

    if not visited_store and not visited_roof and math.hypot(px - (-623.0), py - (-230.0)) <= 120.0:
        return (
            "on_foot_approach",
            "confirmed",
            "侦察珠宝店 · 戴好眼镜从正门进店",
            {
                "stage_id": "jewelry_setup1:in_store_photos",
                "goal": "走正门戴上特制眼镜进入范吉利科珠宝店，准备中后部一拍三拿金牌",
                "action": "先走正门进入范吉利科珠宝店并留意柜台区与北侧墙角安防设施；准备进店后再按指南去中后部机位。",
                "why": "进店后直接在中后部一次性框拍警报键盘、摄像头和通风口即可快速拿齐室内金牌照片。",
                "op": "步行至珠宝店正门（-632.0, -236.3）进店。",
                "done": "进入范吉利科珠宝店室内。",
                "avoid": ["在门口暴露过久或进店未拍齐三处设施就匆忙离开"],
                "reassess": ["进入珠宝店室内后自动切为店内一拍三机位指引"],
            },
        )

    return None


def _infer_mission_specific_details(
    catalog_key: str,
    mission_rec: dict[str, Any],
    norm: Any,
    objectives: list[dict[str, Any]],
    player_correction: str,
    visual_hint: str,
    raw_telemetry: dict[str, Any] | None = None,
) -> tuple[MissionPhase, Literal["confirmed", "pending_confirmation"], str, dict[str, Any]] | None:
    if catalog_key == "prologue1":
        return _infer_prologue_stage(norm, objectives, player_correction, visual_hint)
    if catalog_key == "armenian3":
        return _infer_armenian3_stage(norm, raw_telemetry, objectives)
    if catalog_key == "jewelry_setup1":
        return _infer_jewelry_setup1_stage(norm, raw_telemetry)

    if catalog_key == "armenian1":
        if (norm.wanted_level or 0) > 0:
            return (
                "lose_wanted",
                "confirmed",
                "富兰克林与拉玛 · 甩开警察并开回西米恩车行",
                {
                    "goal": "在保留所偷跑车的前提下摆脱警察并送回车行",
                    "action": "保住当前目标跑车不要弃车，利用街区连续转弯摆脱警察视线后按黄线回车行。",
                    "why": "本作开篇任务需要保留回收车辆交差，星标闪烁后避免碰撞（金牌要求低车损）。",
                    "op": "驾驶中可用富兰克林特殊能力过急弯（注意不要把车撞毁）。",
                    "done": "通缉解除并驶入西米恩车行黄色光圈。",
                    "avoid": ["中途丢弃目标跑车", "正面冲撞警车"],
                    "reassess": ["通缉星级清零后转向车行交付"],
                },
            )
        if norm.in_vehicle is True:
            return (
                "driving_or_chase",
                "confirmed",
                "富兰克林与拉玛 · 竞速驾驶并保护车况",
                {
                    "goal": "跟随目标线/拉玛驾驶回收跑车返回车行，尽量减少碰撞",
                    "action": "稳控车速跟随路线推进；过弯或穿行电影片场时开富兰克林减速特技避开障碍与行人。",
                    "why": "该关含追逐/竞速路线，碰撞会损失车况且片场路段易误撞演员。",
                    "op": "按画面提示操作方向与富兰克林驾驶特技（默认 CapsLock / 双摇杆按压，以设置为准）。",
                    "done": "抵达停车场或触发警察追击。",
                    "avoid": ["高速硬挤护栏", "在片场路段盲目加速"],
                    "reassess": ["触发 2 星通缉或抵达车行目标点"],
                },
            )
        return (
            "mission_prep",
            "pending_confirmation",
            "富兰克林与拉玛 · 上车前（阶段待确认）",
            {
                "goal": "与拉玛一起前往停放的两辆跑车并上车",
                "action": "跟随拉玛或绿色/蓝色标记走到两辆跑车旁，按画面提示上车。",
                "why": "当前未处于驾驶状态，先确认是否正步行前往选车点或处于开场过场。",
                "op": "靠近跑车按 F（默认键位）上车；若正在过场请等待。",
                "done": "坐进跑车驾驶位，出现车行或拉玛竞速路线。",
                "avoid": ["在未上车前攻击路人引来额外通缉"],
                "reassess": ["上车后转为驾驶阶段"],
            },
        )

    if catalog_key == "armenian2":
        has_enemy = any(isinstance(o, dict) and o.get("role") == "Enemy_Target" for o in objectives)
        if has_enemy and norm.in_vehicle is False:
            return (
                "combat",
                "confirmed",
                "回收行动 · 巷战清理敌对帮派",
                {
                    "goal": "掩护拉玛消灭围堵的巴勒帮成员，注意追逐逃跑摩托",
                    "action": "先找墙体掩体点射清敌；注意地面汽油漏痕或逃跑车手，消灭威胁后再靠近绿标摩托。",
                    "why": "无掩体站桩易被多方向集火；车库门口后续还会刷出持绿摩托逃离的目标。",
                    "op": "靠掩体瞄准头部射击，留意小地图红点。",
                    "done": "敌对红点清除或绿色摩托车目标出现。",
                    "avoid": ["未清场就冲到开阔巷中", "误毁绿色目标摩托车"],
                    "reassess": ["骑上目标摩托车后转入驾驶/脱警"],
                },
            )
        if norm.in_vehicle is True and (norm.wanted_level or 0) == 0:
            return (
                "driving_or_chase",
                "pending_confirmation",
                "回收行动 · 前往或追回目标载具",
                {
                    "goal": "前往任务地点或将回收到的绿色摩托车送回目标点",
                    "action": "沿小地图导航线前往黄色/绿色目标；若在追摩托目标，保持跟车并在直线段尝试拦截。",
                    "why": "此任务包含“驾车去车库”与“追回摩托送回”两段驾驶，具体段别以屏幕底部目标为准。",
                    "op": "跟随小地图 GPS 行驶，按 Num 1 / F8 可由画面确认具体子目标。",
                    "done": "到达车库门口或成功把摩托车交回拉玛/指定点。",
                    "avoid": ["把任务目标摩托车撞进水里或炸毁"],
                    "reassess": ["下车触发剧情或进入红点交火"],
                },
            )

    if catalog_key in ASSASSINATION_KEYS:
        if (norm.wanted_level or 0) > 0:
            return (
                "lose_wanted",
                "confirmed",
                f"{mission_rec.get('title_zh') or mission_rec.get('name')} · 暗杀后撤离脱警",
                {
                    "goal": "暗杀目标后安全脱离警方通缉与交火区",
                    "action": "快速脱离案发点并切换连续拐弯路段摆脱通缉视线。",
                    "why": "暗杀任务在击杀目标后往往伴随通缉或保镖追击，脱离视线才算安全收尾。",
                    "op": "先远离红点/警车集结区，待星标闪烁再降低曝光。",
                    "done": "通缉解除并弹出任务完成提示。",
                    "avoid": ["在目标点原地逗留舔包", "正面与大量增援硬拼"],
                    "reassess": ["通缉星级清零"],
                },
            )
        return (
            "travel_to_target",
            "pending_confirmation",
            f"{mission_rec.get('title_zh') or mission_rec.get('name')} · 暗杀准备/接近",
            {
                "goal": "靠近暗杀目标区域，待确认条件后精准击杀目标",
                "action": "先按黄点/目标标记接近任务区并留意底部提示，切勿在未触发目标前提前打草惊蛇。",
                "why": "莱斯特暗杀任务常有特定时机或目标识别要求（及任务前后股票操作时机）。",
                "op": "到达目标附近后按屏幕提示锁定目标；若需确认股票时机请切换到 L3 或提问。",
                "done": "暗杀目标被确认击杀并进入撤离阶段。",
                "avoid": ["任务前盲目开枪惊跑目标", "混淆不同暗杀任务的股票买卖时机"],
                "reassess": ["屏幕出现红色暗杀目标或触发通缉时"],
            },
        )

    return None


def _concise_action(text: str) -> str:
    first = re.split(r"[。！？\n]", text, maxsplit=1)[0].strip().rstrip("，、；：")
    if len(first) < 45:
        return first + "。"
    split_at = max(first.rfind(separator, 0, 44) for separator in ("，", "；", " "))
    if split_at >= 18:
        return first[:split_at] + "。"
    return first[:44] + "…"


def _objective_cue(raw: dict, objectives: list[dict], correction: str, visual: str, steps: list[dict]) -> str:
    for cue in (correction, raw.get("objective_text"), visual):
        if isinstance(cue, str) and cue.strip():
            return cue.strip()
    # A blip named after a character or a street does not identify a step.
    # Accept a unique full objective on a valid mission marker only.
    if not objectives:
        return ""
    labels = {normalize_mission_name(step["objective"]) for step in steps if step.get("objective")}
    location = raw.get("location") or {}
    player = [location.get(axis) for axis in "xyz"]
    matches = set()
    for obj in objectives:
        if not isinstance(obj, dict) or not isinstance(obj.get("name"), str):
            continue
        if obj.get("role") not in ("Destination_Route", "Vehicle_Or_Item_Target", "Ally_Target", "Enemy_Target"):
            continue
        coords = [obj.get(axis) for axis in "xyz"]
        if not all(type(x) in (int, float) and math.isfinite(x) for x in coords + player):
            continue
        if not any(coords) or math.dist(coords, player) > 250:
            continue
        label = normalize_mission_name(obj["name"])
        if label in labels:
            matches.add(label)
    return next(iter(matches)) if len(matches) == 1 else ""


def _structured_stage(
    catalog_key: str,
    walkthrough: dict,
    clean_steps: list[dict],
    phase: MissionPhase,
    cue: str,
    *,
    approach: str | None,
    allow_keywords: bool = False,
) -> dict | None:
    strategies = [] if walkthrough.get("approaches") else walkthrough.get("stages", [])
    query = normalize_mission_name(cue)

    def matches(text: str) -> bool:
        normalized = normalize_mission_name(text)
        return len(normalized) >= 2 and normalized in query

    # Match explicit goals before shorter keywords. Never select by phase alone.
    explicit = [step for step in clean_steps if step.get("objective") and (
        matches(step["objective"]) if allow_keywords else normalize_mission_name(step["objective"]) == query
    )]
    hints = [stage for stage in strategies if allow_keywords and any(matches(word) for word in stage["keywords"])]
    step = explicit[0] if len(explicit) == 1 else None
    stage = hints[0] if len(hints) == 1 else None
    if step:
        stage = next((s for s in strategies if step["id"] == f"{catalog_key}:{s['stage_id']}"), None)
    elif len(explicit) > 1 or len(hints) > 1:
        return None
    card = next((card for card in mission_cards(catalog_key, approach)
                 if allow_keywords and card["card_type"] == "mechanic"
                 and any(matches(tag) for tag in card["tags"])), None)
    if not (step or stage):
        if not card:
            return None
        return {
            "goal": card.get("title") or card["tags"][0],
            "action": card["hints"]["direction"],
            "why": card["hints"]["approach"],
            "op": "按当前目标的画面指示操作。",
            "detail": card["hints"]["walkthrough"],
            "done": "任务字幕更新。",
            "avoid": [item["issue"] for item in walkthrough.get("fails", [])],
            "reassess": ["任务字幕、目标标记或可用角色改变时重新判断"],
            "phase": "interaction_or_special",
        }
    if step and not re.search(r"[\u3400-\u9fff]", step["direction"]) and stage:
        # Use the Chinese stage as the action while retaining confirmed step controls.
        direction, action = stage["short_tip"], stage["detail"]
    elif step:
        direction, action = step["direction"], step["action"]
    else:
        direction, action = stage["short_tip"], stage["detail"]
    # Prefer a matched jam fix or a mission-scoped card when the player describes a blocker.
    fix = next((item["fix"] for item in walkthrough.get("stuck_fixes", [])
                if any(matches(word) for word in item["symptom_keywords"])), "")
    controls = story_knowledge().get("controls_pc", {})
    buttons = [controls[binding] for binding in (step or {}).get("controls", []) if binding in controls]
    warnings = [*(stage or {}).get("avoid", []), *(item["issue"] for item in walkthrough.get("fails", []))]
    return {
        "stage_id": step["id"] if step else f"{catalog_key}:{stage['stage_id']}",
        "goal": stage["label"] if stage else step["objective"],
        "action": card["hints"]["direction"] if card else direction,
        "why": fix or (card["hints"]["approach"] if card else action),
        "op": "；".join(buttons) or "按当前目标的画面指示操作。",
        "detail": card["hints"]["walkthrough"] if card else action,
        "done": (step or {}).get("completion") or "完成此目标并出现新任务指示。",
        "avoid": warnings,
        "reassess": ["任务字幕、目标标记或可用角色改变时重新判断"],
        "phase": (step or {}).get("phase") or (stage or {}).get("phase") or phase,
    }


def _infer_stage_from_telemetry(
    catalog_key: str | None,
    mission_rec: dict[str, Any],
    knowledge_gap: bool,
    norm: Any,
    raw_telemetry: dict[str, Any],
    objectives: list[dict[str, Any]],
    player_correction: str,
) -> tuple[MissionPhase, Literal["confirmed", "pending_confirmation"], str, dict[str, Any]]:
    is_mission = bool(raw_telemetry.get("is_mission_active"))
    title = str(mission_rec.get("title_zh") or mission_rec.get("name") or catalog_key or "当前任务")
    primary_obj = _pick_primary_objective(objectives)
    has_enemy = any(isinstance(o, dict) and o.get("role") == "Enemy_Target" for o in objectives)
    has_route = any(isinstance(o, dict) and o.get("role") == "Destination_Route" for o in objectives)
    has_ally = any(isinstance(o, dict) and o.get("role") == "Ally_Target" for o in objectives)
    has_veh_item = any(isinstance(o, dict) and o.get("role") == "Vehicle_Or_Item_Target" for o in objectives)

    if not is_mission:
        if (norm.wanted_level or 0) > 0:
            return (
                "lose_wanted",
                "confirmed",
                "自由探索 · 通缉避险",
                {
                    "goal": "在自由模式下摆脱当前警方通缉",
                    "action": "遵循实时消星策略脱离警方视线，避免在失联原地停死。",
                    "why": "目前未在主线/支线任务中，安全摆脱通缉即可恢复自由探索。",
                    "op": "利用连续街区转弯脱离视线锥；必要时按 Num 1 / F8 查看画面。",
                    "done": "右上角通缉星标清零。",
                    "avoid": ["在警车直线视野内停车", "单轮爆胎即盲目高速跳车"],
                    "reassess": ["星标闪烁态切换或星级归零"],
                },
            )
        return (
            "freeroam",
            "confirmed",
            "自由探索",
            {
                "goal": "寻找可接任务标记或自由行动",
                "action": "打开暂停地图查看可接主线/陌生人与怪咖字母图标，按主角颜色前往。",
                "why": "当前遥测显示未处于活跃任务脚本中。",
                "op": "按 Esc 打开地图选择目标图标设置导航线（默认键位）。",
                "done": "驶入任务触发区域开启新任务。",
                "avoid": ["误把未收录或无任务标记状态当成任务卡关"],
                "reassess": ["任务脚本激活（is_mission_active 变为 True）"],
            },
        )

    # Check explicit player correction cues first
    corr_low = player_correction.lower()
    if any(w in corr_low for w in ("过场", "动画", "等队友", "卡住剧情", "cutscene", "wait")):
        return (
            "wait_cutscene_or_ally",
            "confirmed",
            f"{title} · 等待剧情/队友（玩家纠偏）",
            {
                "goal": "配合当前剧情节点或等待队友到位",
                "action": "按玩家补充的当前情况，先原地配合等待过场/队友跟上，不要强行跑离触发区。",
                "why": "玩家主动纠偏优先于滞后遥测，过场或队友行进期强行脱离常导致重来。",
                "op": "保持在队友蓝标或黄色区域附近，留意字幕指示。",
                "done": "下一段操作提示或新目标标记出现。",
                "avoid": ["提前跑离队友过远", "对友方角色开火"],
                "reassess": ["新目标标记或操作提示出现"],
            },
        )
    if any(w in corr_low for w in ("密码", "黑客", "破解", "手机", "拍照", "交互", "门", "hack")):
        return (
            "interaction_or_special",
            "confirmed",
            f"{title} · 交互/特殊操作（玩家纠偏）",
            {
                "goal": "完成当前界面或场景内的特殊交互操作",
                "action": "严格按游戏左上角提示按键操作；若界面提示不清，按 Num 1 / F8 截图识别具体操作。",
                "why": "玩家指出当前处于交互/解谜节点，不同小游戏键位以游戏实时提示为准。",
                "op": "不要盲猜 E 键，优先核对左上角操作提示。",
                "done": "交互界面完成并切换至下一个目标。",
                "avoid": ["未看提示盲按按键导致退出小游戏或误触发"],
                "reassess": ["交互结束且目标更新"],
            },
        )

    dist_m = primary_obj.get("distance_m") if primary_obj else None
    dist_val = float(dist_m) if isinstance(dist_m, (int, float)) else None

    if has_enemy and (norm.wanted_level or 0) == 0:
        return (
            "combat",
            "confirmed" if not knowledge_gap else "pending_confirmation",
            f"{title} · 交火清理敌对目标",
            {
                "goal": "清除小地图红色敌对目标并保障生存",
                "action": "依托掩体优先处理近距红色敌人，留意队友蓝标位置与生命护甲。",
                "why": "小地图存在明确 Enemy_Target 红标且当前处于任务交战态。",
                "op": "按 Q 进入掩体（默认键位），右键瞄准点射；血量偏低时退回掩体换弹补防。",
                "done": "敌对红标全部清除或任务转为撤离/下一地点。",
                "avoid": ["无掩体冲向多把步枪火力线", "误伤任务保护目标"],
                "reassess": ["红标清空、出现黄色路线或触发通缉"],
            },
        )

    if (norm.wanted_level or 0) > 0:
        phase: MissionPhase = "escape_scene" if has_route else "lose_wanted"
        return (
            phase,
            "confirmed" if phase == "lose_wanted" else "pending_confirmation",
            f"{title} · {'带通缉撤离路线' if has_route else '摆脱通缉'}",
            {
                "goal": "在通缉压力下完成撤离或摆脱警方追踪",
                "action": (
                    "沿黄色导航路线脱离现场并同步规避正面警力阻截。"
                    if has_route
                    else "按实时消星策略切断警方视线，待星级归零后推进任务。"
                ),
                "why": "当前处于任务期间且带有通缉星级。",
                "op": "保持机动并关注小地图警力视野锥；不确定当前子阶段时按 Num 1 / F8 识图。",
                "done": "到达撤离点或通缉清零。",
                "avoid": ["在任务要求保留载具时随意弃车"],
                "reassess": ["通缉解除或目标点转换"],
            },
        )

    if has_route or has_veh_item:
        if norm.in_vehicle is True:
            if dist_val is not None and dist_val <= 35.0:
                return (
                    "on_foot_approach",
                    "pending_confirmation",
                    f"{title} · 即将抵达目标点（待确认是否需下车）",
                    {
                        "goal": "平稳停入目标点并确认下一步是交接、步行接近还是交互",
                        "action": "减速驶入标记位置，观察屏幕底部字幕提示，必要时按 Num 1 / F8 识图确认。",
                        "why": f"距目标标记仅约 {dist_val:.0f}m，不同任务在此可能直接触发过场或要求下车。",
                        "op": "先平稳停车再决定是否按 F 下车。",
                        "done": "触发下一段字幕/过场或目标标记更新。",
                        "avoid": ["高速冲过头撞飞任务 NPC 或关键载具"],
                        "reassess": ["下车后或目标坐标变化后"],
                    },
                )
            return (
                "driving_or_chase" if has_veh_item else "travel_to_target",
                "pending_confirmation",
                f"{title} · 驾车前往任务标记",
                {
                    "goal": "安全驾驶前往当前黄色/绿色任务目标点",
                    "action": "沿小地图导航线稳健行驶至目标附近，留意途中是否有对话或突发追逐。",
                    "why": "当前在车内且存在明确导航目标，无敌对红标或通缉干扰。",
                    "op": "跟随小地图路线行驶；若屏幕出现特殊目标变化请按 Num 1 / F8 确认。",
                    "done": "抵达目标区域触发下一步剧情或操作。",
                    "avoid": ["在任务对话期提前胡乱开火或撞毁载具"],
                    "reassess": ["距目标进入 35m 内或出现红色敌人/通缉"],
                },
            )
        # On foot
        if dist_val is not None and dist_val <= 60.0:
            return (
                "on_foot_approach",
                "pending_confirmation",
                f"{title} · 步行接近目标",
                {
                    "goal": "步行接近任务目标点并留意交互或潜行要求",
                    "action": "步行向当前标记推进，注意观察是否需要潜行、掩体或特定按键交互。",
                    "why": "玩家处于步行且接近目标范围；具体是否需潜行或对话以画面提示为准。",
                    "op": "靠近后先看屏幕底部与左上角提示，不确定的画面元素按 Num 1 / F8 识别。",
                    "done": "触发交互提示、过场或目标更新。",
                    "avoid": ["未看清目标要求就直接拔枪引起混战"],
                    "reassess": ["目标角色变化或战斗/互动开始"],
                },
            )
        return (
            "travel_to_target",
            "pending_confirmation",
            f"{title} · 前往目标",
            {
                "goal": "前往当前任务标记位置",
                "action": (
                    f"目标距离约 {dist_val:.0f}m，建议寻找附近安全车辆驾车沿小地图标记前往。"
                    if dist_val is not None and dist_val > 180.0
                    else "按小地图标记方向步行或乘车前往。"
                ),
                "why": "当前未处于交战或通缉态，首要推进是抵达任务坐标。",
                "op": "对照小地图路由标记推进。",
                "done": "进入目标附近 50m 范围。",
                "avoid": ["中途挑衅警察拖延任务"],
                "reassess": ["上车、接近目标或触发敌人/通缉"],
            },
        )

    if has_ally:
        return (
            "wait_cutscene_or_ally",
            "pending_confirmation",
            f"{title} · 跟随队友 / 等待剧情推进",
            {
                "goal": "跟随蓝色队友标记或等待对话/过场推进",
                "action": "靠近蓝色队友标记保持同步移动，观察屏幕底部字幕指示；若不确定请按 Num 1 / F8 识图。",
                "why": "当前仅见队友标记而无路径点或敌人标记，通常为对话跟随或过场衔接段。",
                "op": "跟随蓝标移动或原地等待字幕出现。",
                "done": "出现新的黄色路径点、红色敌人或操作提示。",
                "avoid": ["离队友过远触发任务警告", "攻击队友"],
                "reassess": ["新目标标记出现"],
            },
        )

    # Insufficient objective signals -> explicitly pending_confirmation (never auto-advance by timer!)
    return (
        "mission_prep",
        "pending_confirmation",
        f"{title} · 阶段待确认",
        {
            "goal": "确认当前任务目标并避免误判阶段",
            "action": "请核对屏幕底部的任务目标，按 F9 补充原文或按 F8 识图。",
            "why": "系统不凭经过时间猜测任务进度；缺少目标 Blip 或画面信息时必须保持保守。",
            "op": "按 Num 1 / F8 触发单帧游戏窗口分析，或按 F9 直接告诉引路人当前字幕。",
            "done": "确认当前子目标或遥测出现新的任务标记。",
            "avoid": ["按固定攻略顺序盲目操作导致任务失败"],
            "reassess": ["获得画面识别结果、玩家纠偏或新任务标记"],
        },
    )


def _infer_current_stage(
    catalog_key: str | None,
    mission_rec: dict[str, Any],
    norm: Any,
    raw_telemetry: dict[str, Any],
    objectives: list[dict[str, Any]],
    player_correction: str,
    visual_hint: str,
    kb_context: dict,
) -> tuple[MissionPhase, Literal["confirmed", "pending_confirmation"], str, dict[str, Any]]:
    baseline = _infer_stage_from_telemetry(
        catalog_key, mission_rec, kb_context["knowledge_gap"], norm, raw_telemetry, objectives, player_correction,
    )
    if not catalog_key or not raw_telemetry.get("is_mission_active"):
        return baseline
    cue = _objective_cue(raw_telemetry, objectives, player_correction, visual_hint, kb_context["clean_steps"])
    structured = _structured_stage(
        catalog_key, kb_context["walkthrough"], kb_context["clean_steps"], baseline[0],
        cue, approach=kb_context["approach"], allow_keywords=bool(player_correction),
    ) if cue else None
    # Keep detailed hand-written guidance for an explicitly described prologue
    # subtask. A broad phase alone must never supply the corresponding story ID.
    specific = _infer_mission_specific_details(
        catalog_key, mission_rec, norm, objectives, player_correction, visual_hint, raw_telemetry,
    )
    if specific and catalog_key == "prologue1" and player_correction and specific[1] == "confirmed":
        return specific
    if not structured:
        if cue and not player_correction and not norm.wanted_level:
            # Preserve an unrecognised live goal without binding an unrelated guide step.
            title = mission_rec.get("title_zh") or catalog_key
            goal = " ".join(cue.split())[:80]
            return baseline[0], "pending_confirmation", f"{title} · 阶段待确认", {
                "goal": goal, "action": f"当前目标：{goal}",
                "why": "已收到目标文字，暂时无法唯一匹配攻略步骤。",
                "op": "按 F8 核对画面，或用 F9 补充当前遇到的问题。",
                "done": "画面出现新的任务目标。",
                "avoid": [], "reassess": ["目标文字变化"],
            }
        if specific and (catalog_key in ("prologue1", "armenian2", "armenian3", "jewelry_setup1")
                         or (catalog_key == "armenian1" and norm.wanted_level)):
            return specific
        return baseline
    title = mission_rec.get("title_zh") or catalog_key
    return structured["phase"], "confirmed", f"{title} · {structured['goal']}", structured


class MissionCoordinator:
    """Tracks mission resets (death/retry/mission switch) and coordinates Mission + Evasion layers."""

    def __init__(self, evasion_tracker: EvasionTracker | None = None) -> None:
        self.evasion_tracker = evasion_tracker or EvasionTracker(spots=load_evasion_spots())
        self._last_script: str | None = None
        self._last_is_mission: bool = False
        self._last_pos: tuple[float, float, float] | None = None
        self._last_was_dead: bool = False
        self._last_hp: float | None = None
        self._last_stage: tuple[MissionPhase, str | None] | None = None
        self.context_epoch: int = 1
        self.player_correction: str = ""
        self._correction_deadline = 0.0
        self.visual_summary: str = ""
        self.visual_summary_epoch: int = 0
        self.story_chapter: int | None = None
        self.big_score_finished = False
        self._event_cooldowns: dict[str, int] = {}

    def set_player_correction(self, text: str) -> None:
        cleaned = text.strip()
        self._correction_deadline = time.monotonic() + 300.0 if cleaned else 0.0
        if cleaned != self.player_correction:
            self.player_correction = cleaned
            self.context_epoch += 1

    def clear_player_correction(self) -> None:
        self.set_player_correction("")

    def expire_player_correction(self) -> None:
        if self.player_correction and time.monotonic() >= self._correction_deadline:
            self.clear_player_correction()

    def set_visual_summary(self, summary: str) -> None:
        self.visual_summary = summary.strip()
        self.visual_summary_epoch = self.context_epoch

    def _detect_reset(self, raw_telemetry: dict[str, Any], norm: Any) -> str | None:
        if not raw_telemetry:
            return None
        script = str(raw_telemetry.get("active_mission_script") or "freeroam")
        is_mission = bool(raw_telemetry.get("is_mission_active"))
        status = raw_telemetry.get("player_status") or {}
        is_dead_flag = bool(status.get("is_dead") is True) or (
            norm.health_ratio is not None and norm.health_ratio <= 0.0
        )

        curr_pos = (norm.px, norm.py, norm.pz) if (norm.px is not None and norm.py is not None and norm.pz is not None) else None
        reason: str | None = None

        if is_dead_flag and not self._last_was_dead:
            reason = "player_died"
        elif self._last_was_dead and not is_dead_flag and (
            status.get("is_dead") is False or (norm.health_ratio is not None and norm.health_ratio > 0)
        ):
            reason = "respawn_or_retry"
        elif self._last_script is not None and script != self._last_script:
            reason = f"mission_switched:{self._last_script}->{script}"
        elif self._last_is_mission and not is_mission:
            reason = "mission_ended_or_failed"
        elif not self._last_is_mission and is_mission:
            reason = "mission_started"
        elif (
            is_mission
            and self._last_pos is not None
            and curr_pos is not None
            and math.dist(self._last_pos, curr_pos) >= 220.0
            and self._last_hp is not None
            and norm.health_ratio is not None
            and norm.health_ratio >= 0.95
            and self._last_hp < 0.75
        ):
            reason = "checkpoint_reload"

        previously_observed = self._last_script is not None
        self._last_script = script
        self._last_is_mission = is_mission
        self._last_was_dead = is_dead_flag
        self._last_hp = norm.health_ratio
        if curr_pos is not None:
            self._last_pos = curr_pos

        if reason is not None:
            self.evasion_tracker.reset()
            if reason != "mission_started" or previously_observed:
                self.player_correction = ""
                self._correction_deadline = 0.0
                self.visual_summary = ""
            self.context_epoch += 1
        return reason

    def evaluate(
        self,
        raw_telemetry: dict[str, Any] | None,
        *,
        telemetry_stale: bool = False,
        now_ms: int | None = None,
        hint_level: HintLevel = "direction",
    ) -> CoordinatedGuidance:
        telem = raw_telemetry or {}
        norm = normalize_telemetry(telem, telemetry_stale=telemetry_stale)
        self.expire_player_correction()
        reset_reason = self._detect_reset(telem, norm) if not telemetry_stale else None

        kb_ctx = get_tactical_context(telem, include_pois=False)
        catalog_key = kb_ctx.get("resolved_catalog_key")
        mission_rec = kb_ctx.get("mission") or {}
        clean_steps = kb_ctx.get("clean_steps") or []
        walkthrough = kb_ctx["walkthrough"]
        approach = kb_ctx["approach"]
        if not telemetry_stale:
            active = telem.get("is_mission_active") is True
            chapter = walkthrough.get("chapter") if active else telem.get("chapter")
            if telem.get("story_completed") is True:
                self.big_score_finished = True
                if not active:
                    chapter = 6
            elif active and catalog_key in ENDING_KEYS:
                self.big_score_finished = True
            elif not active and _clean_protagonist(telem.get("protagonist")) == "Trevor":
                chapter = max(2, chapter) if type(chapter) is int and chapter <= 6 else 2
            if type(chapter) is int and 1 <= chapter <= 6:
                self.story_chapter = max(self.story_chapter or 1, chapter)
        coverage_tier = str(kb_ctx.get("coverage_tier") or "missing_data")
        knowledge_gap = bool(kb_ctx.get("knowledge_gap", True))
        objectives = telem.get("active_objectives") if isinstance(telem.get("active_objectives"), list) else []

        constraints = _classify_mission_vehicle_constraint(catalog_key, objectives)
        mission_title = str(
            mission_rec.get("title_zh")
            or mission_rec.get("name")
            or catalog_key
            or ("自由探索" if not telem.get("is_mission_active") else telem.get("active_mission_script", "未知任务"))
        )

        # Death / failure state takes immediate mission priority
        status = telem.get("player_status") or {}
        if bool(status.get("is_dead") is True) or (norm.health_ratio is not None and norm.health_ratio <= 0.0):
            stage_guidance = StageGuidance(
                mission_key=str(catalog_key or telem.get("active_mission_script") or "freeroam"),
                mission_title=mission_title,
                phase="failure_or_retry",
                phase_label=MISSION_PHASE_LABELS["failure_or_retry"],
                stage_confidence="confirmed",
                substage_label=f"{mission_title} · 失败/阵亡重试",
                current_goal="等待重启检查点或选择重试任务",
                next_action="角色已阵亡/任务中断，按画面提示重试检查点（切入新阶段后助手会自动重置状态）。",
                why="检测到生命值归零或死亡状态，旧阶段与旧消星缓存已清空。",
                operation_needed="留意游戏内「重试 / 跳过」按键提示。",
                completion_check="角色复活并恢复可控状态。",
                avoid=["沿用阵亡前的旧路线与旧建议"],
                reassess_when=["复活或重新载入检查点后"],
                evidence=["[遥测事实] 玩家生命值为 0 或 is_dead=true"],
                uncertainties=[],
                constraints=constraints,
                source_ref=(mission_rec.get("source") or {}).get("url") if isinstance(mission_rec.get("source"), dict) else None,
                coverage_tier=coverage_tier,
                knowledge_gap=knowledge_gap,
                reset_occurred=True,
            )
            self.evasion_tracker.reset()
            evasion_g = self.evasion_tracker.update({"player_status": {"wanted_level": 0}}, now_ms=now_ms, hint_level=hint_level)
            return self._assemble_coordinated(stage_guidance, evasion_g, reset_reason)

        if telemetry_stale or not telem:
            stage_guidance = StageGuidance(
                mission_key=str(catalog_key or "unknown"),
                mission_title=mission_title if telem else "离线模式（无实时遥测）",
                phase="mission_prep" if telem.get("is_mission_active") else "freeroam",
                phase_label="遥测不可用 · 待确认",
                stage_confidence="pending_confirmation",
                substage_label="未获取到新鲜遥测",
                current_goal="通过游戏画面或玩家口述确认当前任务与进度",
                next_action=(
                    f"玩家纠偏生效中：{self.player_correction}（可按 Num 1 / F8 结合游戏窗口画面分析）"
                    if self.player_correction
                    else "当前无实时遥测，请看游戏左下角/底部提示；按 Num 1 / F8 分析游戏画面，或按 F9 提问并补充当前位置。"
                ),
                why="遥测插件未启用或超过 5 秒未更新，无法自动读取任务脚本与警情。",
                operation_needed="按 Num 1 / F8 截取 GTA 游戏窗口分析，或按 F9 输入当前任务。",
                completion_check="恢复实时遥测或获得画面/玩家确认。",
                avoid=["在无遥测时盲信过时提示"],
                reassess_when=["遥测恢复更新", "执行一次画面分析或玩家纠偏"],
                evidence=([f"[玩家纠偏] {self.player_correction}"] if self.player_correction else []),
                uncertainties=["[未知] 无实时任务脚本、坐标、血量与通缉星级数据"],
                constraints=constraints,
                coverage_tier=coverage_tier,
                knowledge_gap=True,
                reset_occurred=bool(reset_reason),
            )
            evasion_g = self.evasion_tracker.update(
                telem if telem else None,
                now_ms=now_ms,
                hint_level=hint_level,
                telemetry_stale=True,
                constraints=constraints,
            )
            return self._assemble_coordinated(stage_guidance, evasion_g, reset_reason)

        # Normal fresh telemetry path
        vis = self.visual_summary if self.visual_summary_epoch == self.context_epoch else ""
        m_phase, m_conf, sub_label, fields = _infer_current_stage(
            catalog_key, mission_rec, norm, telem, objectives, self.player_correction, vis, kb_ctx,
        )

        # Only publish an objective ID supported by evidence from this frame.
        stage_id = fields.get("stage_id") if m_conf == "confirmed" else None
        if telem.get("is_mission_active") and not stage_id and not self.player_correction:
            m_conf = "pending_confirmation"
            if not catalog_key:
                sub_label = "任务进行中 · 任务名待确认"
            elif "待确认" not in sub_label:
                sub_label += "（阶段待确认）"
        stage = (m_phase, stage_id)
        if self._last_stage is not None and stage != self._last_stage:
            self.context_epoch += 1
        self._last_stage = stage

        if catalog_key in ASSASSINATION_KEYS and telem.get("is_mission_active"):
            stocks = walkthrough.get("stock_guide", [])
            detail = [fields.get("detail") or fields["op"]]
            detail.extend(f"{row['timing']}：{row['action']}" for row in stocks)
            fields["detail"] = "\n".join(detail)
        nearby_optional = resolve_catalog_key(str(telem.get("available_mission_script") or ""))
        reminder = None
        if not telemetry_stale and not telem.get("is_mission_active"):
            if nearby_optional is None:
                for objective in objectives:
                    if not isinstance(objective, dict) or not isinstance(objective.get("distance_m"), (int, float)):
                        continue
                    if 0 <= objective["distance_m"] <= 45:
                        name = normalize_mission_name(str(objective.get("name") or ""))
                        nearby_optional = next((
                            key for key in ASSASSINATION_KEYS
                            if name and name in {
                                normalize_mission_name(name) for name in (
                                    story_knowledge()["missions"][key]["title_zh"],
                                    story_knowledge()["missions"][key]["name"],
                                    *story_knowledge()["missions"][key]["aliases"],
                                )
                            }
                        ), None)
                        if nearby_optional:
                            break
        if not telemetry_stale and not telem.get("is_mission_active") and nearby_optional in ASSASSINATION_KEYS:
            upcoming = story_knowledge()["missions"][nearby_optional]
            reminder = upcoming["stock_guide"][0]["action"]
            if nearby_optional != "assassin_valet" and not self.big_score_finished:
                reminder = "先别接这项可选暗杀，等《大干一票》结算后再回来。" + reminder
            fields = {**fields, "goal": upcoming["title_zh"], "action": reminder}
        if (
            not telemetry_stale
            and not telem.get("is_mission_active")
            and not telem.get("is_cutscene_active")
            and (norm.wanted_level or 0) == 0
            and reminder is None
        ):
            now = now_ms if now_ms is not None else int(time.monotonic() * 1000)
            matched_event = _match_random_event_reminder(telem, self.story_chapter or 1, self._event_cooldowns, now)
            if matched_event is not None:
                ev_id, ev_title, ev_reminder = matched_event
                self._event_cooldowns[ev_id] = now + 600_000
                reminder = ev_reminder
                sub_label = ev_title
                fields = {**fields, "goal": ev_title, "action": ev_reminder}
        if catalog_key in ASSASSINATION_KEYS - {"assassin_valet"} and not self.big_score_finished:
            reminder = "可选暗杀的投资机会可留到《大干一票》结算后。若本次继续，可在详细指引查看该任务的股票时机。"
        sources = walkthrough.get("approaches", {}).get(approach, walkthrough).get("sources", [])
        src_url = " | ".join(sources) or ((mission_rec.get("source") or {}).get("url")
                                          if isinstance(mission_rec.get("source"), dict) else None)
        ev_list: list[str] = [f"[遥测事实] 脚本={telem.get('active_mission_script')}, 载具={'在车内' if norm.in_vehicle else '步行'}, 通缉={norm.wanted_level or 0}星"]
        if catalog_key and mission_rec:
            ev_list.append(f"[知识库] 匹配条目={catalog_key}（覆盖分级={coverage_tier}，清洗有效步数={len(clean_steps)}）")
        if self.player_correction:
            ev_list.insert(0, f"[玩家纠偏] {self.player_correction}")
        if vis:
            ev_list.append(f"[画面推断] {vis[:100]}")

        un_list: list[str] = []
        if m_conf == "pending_confirmation":
            un_list.append("[待确认] 仅凭当前遥测无法锁定任务内精确子步骤，需要屏幕目标文本、画面分析或玩家纠偏确认")
        if knowledge_gap:
            un_list.append("[知识缺口] 当前任务资料不完整或含未核验残句，已启用按需画面/通用阶段兜底")

        # Update constraints for mission phase
        non_evasion_mission = bool(
            telem.get("is_mission_active")
            and m_phase in ("combat", "driving_or_chase", "travel_to_target", "interaction_or_special")
        )
        eff_constraints = MissionEvasionConstraints(
            preserve_vehicle=constraints.preserve_vehicle,
            preserve_vehicle_reason=constraints.preserve_vehicle_reason,
            preserve_allies=constraints.preserve_allies,
            suppress_general_evasion=non_evasion_mission,
            mission_goal_summary=fields["goal"],
        )

        stage_guidance = StageGuidance(
            mission_key=str(catalog_key or telem.get("active_mission_script") or "freeroam"),
            mission_title=mission_title,
            phase=m_phase,
            phase_label=MISSION_PHASE_LABELS.get(m_phase, m_phase),
            stage_confidence=m_conf,
            substage_label=sub_label,
            current_goal=fields["goal"],
            next_action=fields["action"],
            why=fields["why"],
            operation_needed=fields["op"],
            completion_check=fields["done"],
            avoid=list(fields["avoid"]),
            reassess_when=list(fields["reassess"]),
            evidence=ev_list,
            uncertainties=un_list,
            constraints=eff_constraints,
            source_ref=src_url,
            coverage_tier=coverage_tier,
            knowledge_gap=knowledge_gap,
            reset_occurred=bool(reset_reason),
            stage_id=stage_id,
            stage_detail=fields.get("detail", ""),
            reminder=reminder,
            briefing=mission_brief(catalog_key, approach) if catalog_key else "",
            chapter=self.story_chapter,
        )

        evasion_g = self.evasion_tracker.update(
            telem,
            now_ms=now_ms,
            hint_level=hint_level,
            telemetry_stale=telemetry_stale,
            constraints=eff_constraints,
            use_legacy_spot_navigation=bool(self.evasion_tracker.spots),
        )
        return self._assemble_coordinated(stage_guidance, evasion_g, reset_reason)

    @staticmethod
    def _assemble_coordinated(
        mission: StageGuidance,
        evasion: EvasionGuidance,
        reset_reason: str | None,
    ) -> CoordinatedGuidance:
        # Decide coordination priority:
        # 1. If not wanted or telemetry missing on mission -> mission leads (or telemetry notice)
        # 2. If in mission & phase is NOT lose_wanted/escape_scene -> mission goal leads,
        #    EXCEPT urgent survival/vehicle danger (priority >= 80, e.g. fire/critical/re_exposed) temporarily takes priority
        #    while explicitly noting mission impact!
        # 3. In freeroam or mission phase == lose_wanted -> evasion leads.
        if evasion.wanted_level <= 0 or evasion.phase == "telemetry_unavailable":
            primary_source: Literal["mission", "evasion", "hybrid_urgent"] = "mission"
            primary_action = mission.next_action
            title = mission.substage_label
        elif mission.constraints.suppress_general_evasion:
            if evasion.priority >= 80:
                primary_source = "hybrid_urgent"
                impact = (
                    f"（注意任务约束：{mission.constraints.preserve_vehicle_reason}）"
                    if mission.constraints.preserve_vehicle
                    else f"（完成后回归任务目标：{mission.current_goal}）"
                )
                primary_action = f"紧急避险：{evasion.primary_action} {impact}".strip()
                title = f"⚠ 紧急避险 · {mission.mission_title}"
            else:
                primary_source = "mission"
                primary_action = f"{mission.next_action}（兼顾警情：{evasion.phase_label}）"
                title = mission.substage_label
        else:
            primary_source = "evasion"
            primary_action = evasion.primary_action
            title = f"{evasion.wanted_level}星 · {evasion.phase_label}"

        conf_tag = " [阶段待确认]" if mission.stage_confidence == "pending_confirmation" else ""
        # L1: strictly ONE concise sentence for immediate action
        l1 = _concise_action(primary_action)

        # L2: adds method, brief rationale, avoid & reassess conditions (no full guide dump)
        avoid_all = list(dict.fromkeys([*(mission.avoid if primary_source != "evasion" else []), *(evasion.avoid_actions if evasion.wanted_level > 0 else [])]))
        reassess_all = list(dict.fromkeys([*mission.reassess_when, *(evasion.reassess_triggers if evasion.wanted_level > 0 else [])]))
        rationale = evasion.rationale if primary_source == "evasion" else mission.why
        l2_lines = [f"目标：{mission.current_goal}{conf_tag}"]
        if primary_action != l1 and primary_action != rationale:
            l2_lines.append(primary_action)
        l2_lines.append(f"理由：{rationale}")
        if mission.operation_needed != "按当前目标的画面指示操作。":
            l2_lines.append(f"操作：{mission.operation_needed}")
        if avoid_all:
            l2_lines.append(f"避免：{avoid_all[0]}")
        if reassess_all:
            l2_lines.append(f"留意：{reassess_all[0]}")
        l2 = "\n".join(l2_lines)

        ev_all = list(dict.fromkeys([*mission.evidence, *evasion.evidence]))
        un_all = list(dict.fromkeys([*mission.uncertainties, *evasion.uncertainties]))
        src_txt = mission.source_ref or (evasion.hud_hint.get("source_ref") if evasion.wanted_level > 0 else None)
        l3_lines = [
            f"1. {mission.current_goal}{conf_tag}",
            f"2. {mission.stage_detail or primary_action}",
            f"3. {mission.operation_needed}",
            f"完成标志：{mission.completion_check}",
        ]
        if evasion.wanted_level > 0 and primary_source == "mission":
            l3_lines.append(f"同时留意（{evasion.phase_label}）：{evasion.primary_action}")
        if avoid_all:
            l3_lines.append(f"避免：{'；'.join(avoid_all[:3])}")
        if conf_tag:
            l3_lines.append("若与画面不符，按 F8 识图或用 F9 补充当前目标。")
        l3_lines.append(f"来源：{src_txt.split(' | ')[0] if src_txt else '本地实时规则'}")
        l3 = "\n".join(l3_lines)

        return CoordinatedGuidance(
            mission=mission,
            evasion=evasion,
            primary_source=primary_source,
            primary_action=primary_action,
            l1_text=l1,
            l2_text=l2,
            l3_text=l3,
            hud_title=title,
            avoid_actions=avoid_all,
            reassess_triggers=reassess_all,
            evidence=ev_list_merge(ev_all),
            uncertainties=ev_list_merge(un_all),
            reset_reason=reset_reason,
        )


def _match_random_event_reminder(
    telem: dict[str, Any],
    chapter: int,
    cooldowns: dict[str, int],
    now_ms: int,
) -> tuple[str, str, str] | None:
    """Match a chapter-gated protagonist + zone random-event reminder."""
    protagonist = _clean_protagonist(telem.get("protagonist"))
    if not protagonist:
        return None
    loc = telem.get("location") or {}
    if not isinstance(loc, dict):
        return None
    zone_code = str(loc.get("zone_code") or "").strip().upper()
    zone_name = str(loc.get("zone_name") or "").strip().casefold()
    if not zone_code and not zone_name:
        return None
    for event in random_events():
        event_id = str(event.get("event_id") or "").strip()
        if not event_id or cooldowns.get(event_id, 0) > now_ms:
            continue
        if protagonist not in (event.get("protagonists") or []):
            continue
        min_ch = event.get("min_chapter", 1)
        max_ch = event.get("max_chapter")
        if isinstance(min_ch, int) and chapter < min_ch:
            continue
        if isinstance(max_ch, int) and chapter > max_ch:
            continue
        codes = {str(c).strip().upper() for c in (event.get("zone_codes") or []) if c}
        keywords = [str(kw).strip().casefold() for kw in (event.get("zone_keywords") or []) if kw]
        code_hit = bool(zone_code and zone_code in codes)
        name_hit = bool(zone_name and any(kw in zone_name for kw in keywords))
        if code_hit or name_hit:
            title = str(event.get("title") or event_id)
            reminder = str(event.get("reminder") or "").strip()
            if reminder:
                return (event_id, title, reminder)
    return None


def ev_list_merge(items: list[str]) -> list[str]:
    return list(dict.fromkeys(x for x in items if x))
