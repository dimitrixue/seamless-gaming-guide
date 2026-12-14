from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
import json
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp

from core.adapter_base import BaseGameAdapter, discover_manifests
from core.guide_agent import LlmGuideAgent
from core.http_client import client_session
from core.interfaces import DEFAULT_GUIDE_QUESTION, GuideRequest, HintLevel, ScreenMode
from core.knowledge import FileKnowledgeEngine
from core.llm_client import OpenAICompatibleLlmClient, load_llm_config
from core.models import TelemetryFrame, validate_telemetry_dict
from core.poi_matcher import bearing_to_direction_label
from core.screen_capture import ScreenCaptureService


def _load_frame_from_file(path: Path, game_id: str | None) -> TelemetryFrame:
    with path.open("r", encoding="utf-8") as handle:
        raw = json.load(handle)

    if isinstance(raw, dict) and raw.get("schema_version") == "1.0" and raw.get("game_id"):
        return validate_telemetry_dict(raw)

    if not game_id:
        raise ValueError("Raw telemetry file requires --game to locate its adapter.")

    manifests = discover_manifests()
    entry = manifests.get(game_id)
    if not entry:
        raise ValueError(f"Unknown game_id '{game_id}'. Available: {sorted(manifests.keys())}")

    pkg_dir = entry["directory"]
    mod = importlib.import_module(f"games.{pkg_dir}.adapter")
    for _, obj in inspect.getmembers(mod, inspect.isclass):
        if issubclass(obj, BaseGameAdapter) and obj is not BaseGameAdapter:
            adapter = obj()
            return adapter.transform(raw)
    raise RuntimeError(f"No BaseGameAdapter subclass found in games.{pkg_dir}.adapter")


def _print_enemy_tactics(enemies: list[dict[str, Any]]) -> None:
    if not enemies:
        return
    print("--- [精英 / BOSS 应对] ---", flush=True)
    for entry in enemies[:2]:
        if not isinstance(entry, dict):
            continue
        badge = "[BOSS]" if entry.get("tier") == "boss" else "[精英]"
        status = f" ({entry['status_tag']})" if entry.get("status_tag") else ""
        print(f"{badge} {entry.get('name', '高危目标')}{status}", flush=True)
        if entry.get("weak_points"):
            print("  弱点: " + " · ".join(str(w) for w in entry["weak_points"]), flush=True)
        if entry.get("attack_patterns"):
            print("  招式: " + " · ".join(str(a) for a in entry["attack_patterns"]), flush=True)
        if entry.get("recommended_tools"):
            print("  推荐: " + " · ".join(str(t) for t in entry["recommended_tools"]), flush=True)
        if entry.get("strategy"):
            print("  应对: " + str(entry["strategy"]), flush=True)


def _print_answer(data: dict[str, Any]) -> None:
    hint = data.get("hud_hint") or {}
    print("\n" + "=" * 68)
    print(f"[{hint.get('hint_level', '?').upper()}] {hint.get('title', '指引')}")
    print(hint.get("body", ""))
    if hint.get("direction_deg") is not None:
        print(f"方向: {bearing_to_direction_label(float(hint['direction_deg']))}")
    if hint.get("source_ref"):
        print(f"参考来源: {hint['source_ref']}")
    enemy_tactics = data.get("enemy_tactics") or []
    _print_enemy_tactics(enemy_tactics)
    missables = data.get("missables") or []
    if missables and not enemy_tactics:
        print("防漏提醒: " + " | ".join(missables))
    if data.get("follow_up_prompt"):
        print(f"追问建议: {data['follow_up_prompt']}")
    used_screen = data.get("used_screen", False)
    trigger = data.get("screen_trigger_reason")
    cap = data.get("capture_info") or {}
    screen_desc = f"used_screen={used_screen}"
    if trigger:
        screen_desc += f" ({trigger})"
    if cap.get("saved_path"):
        screen_desc += f" -> {cap['saved_path']}"
    elif cap.get("error"):
        screen_desc += f" [capture_error: {cap['error']}]"
    metrics = data.get("llm_metrics") or {}
    perf_desc = (
        f"latency={metrics.get('latency_ms', '-')}ms "
        f"tokens={metrics.get('total_tokens', '-')} "
        f"passes={metrics.get('passes', '-')}"
    )
    flags = []
    if data.get("correction_applied"):
        flags.append("correction_applied")
    if data.get("fallback_used"):
        flags.append(f"fallback={data.get('fallback_reason')}")
    extra = (" | " + ", ".join(flags)) if flags else ""
    print(f"[{screen_desc} | {perf_desc}{extra}]")
    print("=" * 68 + "\n")


def _print_frame_summary(frame: TelemetryFrame | None) -> None:
    if frame is None:
        print("[state] No telemetry frame available.")
        return
    region = frame.region
    obj = frame.objective
    vitals = frame.vitals
    print(
        f"[state] game={frame.game_id} "
        f"chapter={region.chapter if region else None} "
        f"zone={region.zone_name or region.zone_id if region else None} "
        f"obj={obj.current_text or obj.current_id if obj else None} "
        f"hp={vitals.health if vitals else None}/{vitals.max_health if vitals else None}"
    )


def _print_live_guide_log(payload: dict[str, Any], prompt_label: str) -> None:
    lvl = str(payload.get("hint_level") or "?").upper()
    cached = bool(payload.get("cached"))
    used_screen = bool(payload.get("used_screen"))
    tag = "缓存秒切" if cached else ("VLM识图" if used_screen else "遥测")
    ts = datetime.now().strftime("%H:%M:%S")
    title = str(payload.get("title") or "指引")
    zone = payload.get("zone_display_name")
    zone_txt = f" | {zone}" if zone else ""
    dir_deg = payload.get("direction_deg")
    dir_txt = f" | {bearing_to_direction_label(float(dir_deg))}" if isinstance(dir_deg, (int, float)) else ""
    lat = payload.get("latency_ms")
    toks = payload.get("total_tokens")
    cap_path = payload.get("capture_path")

    print(f"\r\n[{ts}][HUD · {lvl} · {tag}{zone_txt}] {title}{dir_txt}", flush=True)
    if payload.get("body"):
        print(payload["body"], flush=True)
    _print_enemy_tactics(payload.get("enemy_tactics") or [])
    meta_parts = []
    if lat is not None:
        meta_parts.append(f"latency={lat}ms")
    if toks:
        meta_parts.append(f"tokens={toks}")
    if cap_path:
        meta_parts.append(f"capture={cap_path}")
    if meta_parts:
        print("[" + " | ".join(meta_parts) + "]", flush=True)
    sys.stdout.write(prompt_label)
    sys.stdout.flush()


async def _stream_live_logs(server_url: str, get_prompt: Any) -> None:
    ws_url = server_url.rstrip("/").replace("http://", "ws://").replace("https://", "wss://") + "/ws/stream"
    while True:
        try:
            async with client_session() as session:
                async with session.ws_connect(ws_url, heartbeat=15.0) as ws:
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            data = msg.json()
                            if data.get("type") == "guide_log":
                                payload = data.get("payload") or {}
                                if payload.get("source") != "cli":
                                    _print_live_guide_log(payload, get_prompt())
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(1.5)


async def _run_cli(args: argparse.Namespace) -> None:
    hint_level: HintLevel = args.hint_level
    screen_mode: ScreenMode = args.screen_mode
    session_id = args.session_id or args.game or "cli_session"

    agent: LlmGuideAgent | None = None
    if not args.server:
        llm_client = OpenAICompatibleLlmClient(load_llm_config())
        screen_service = ScreenCaptureService(llm_client=llm_client)
        agent = LlmGuideAgent(
            knowledge_engine=FileKnowledgeEngine(),
            llm_client=llm_client,
            screen_capture=screen_service,
        )

    async def resolve_game_and_frame() -> tuple[str, TelemetryFrame | None]:
        if args.telemetry_file:
            frame = _load_frame_from_file(args.telemetry_file, args.game)
            return args.game or frame.game_id, frame
        if args.server:
            async with client_session() as session:
                url = args.server.rstrip("/") + "/api/v1/state"
                async with session.get(url) as resp:
                    state_data = await resp.json()
                    active_id = args.game or state_data.get("active_game_id")
                    if not active_id:
                        raise RuntimeError("Server has no active game; pass --game explicitly.")
                    raw_frame = (state_data.get("games") or {}).get(active_id)
                    frame = validate_telemetry_dict(raw_frame) if raw_frame else None
                    return active_id, frame
        if not args.game:
            raise RuntimeError("Provide --game when running offline without --server or --telemetry-file.")
        return args.game, None

    async def ask_once(
        question: str,
        *,
        level: HintLevel,
        mode: ScreenMode,
        correction: str | None = None,
        image_path: str | None = None,
    ) -> None:
        if args.server and args.game and not args.telemetry_file:
            game_id, frame = args.game, None
        else:
            game_id, frame = await resolve_game_and_frame()
        req = GuideRequest(
            game_id=game_id,
            question=question,
            hint_level=level,
            player_correction=correction,
            screen_mode=mode,
            image_path=image_path,
            session_id=session_id,
            push_to_hud=args.push_to_hud,
        )
        if args.server:
            payload = {**asdict(req), "source": "cli"}
            async with client_session() as session:
                url = args.server.rstrip("/") + "/api/v1/guide/ask"
                async with session.post(url, json=payload) as resp:
                    data = await resp.json()
                    if resp.status >= 400:
                        print(f"[error {resp.status}] {data}")
                        return
                    _print_answer(data)
            return

        assert agent is not None
        ans = await agent.ask(req, frame)
        _print_answer(ans.model_dump(mode="json"))

    if args.once:
        try:
            await ask_once(
                args.once,
                level=hint_level,
                mode=screen_mode,
                correction=args.player_correction,
                image_path=args.image_path,
            )
        finally:
            if agent is not None:
                await agent.llm_client.aclose()
        return

    print(
        "引路人 Guide CLI 已启动。支持带斜杠或直接输入快捷指令:\n"
        "  l1 / l2 / l3 (直接触发对应层级指引) | /l1 /l2 /l3 (仅切换默认层级)\n"
        "  screen [问题] (单帧截屏分析) | /img <路径> | <问题> | /correct <纠偏> | <问题>\n"
        "  /mode auto|always|never | state | reset | quit"
    )
    tier_map: dict[str, HintLevel] = {"l1": "direction", "l2": "approach", "l3": "walkthrough"}
    default_screen_q = "请结合当前游戏画面与遥测，告诉我眼前最值得注意的目标、机关或下一步指引。"
    log_task: asyncio.Task[None] | None = None
    if args.server:
        log_task = asyncio.create_task(
            _stream_live_logs(args.server, lambda: f"[{hint_level}|{screen_mode}] > ")
        )
    try:
        while True:
            try:
                line = (await asyncio.to_thread(input, f"[{hint_level}|{screen_mode}] > ")).strip()
            except (EOFError, KeyboardInterrupt):
                print("\n退出 CLI。")
                break
            if not line:
                continue
            low = line.lower()
            if low in ("/quit", "/exit", "quit", "exit"):
                break
            cmd, _, question = line.partition(" ")
            tier = cmd.lower().removeprefix("/")
            if low in tier_map or (cmd.startswith("/") and tier in tier_map):
                hint_level = tier_map[tier]
                if cmd.startswith("/") and not question:
                    print(f"已切换为 {tier.upper()} ({hint_level})")
                else:
                    await ask_once(question.strip() or DEFAULT_GUIDE_QUESTION, level=hint_level, mode=screen_mode)
                continue
            if low.startswith("/mode "):
                cand = line.split(None, 1)[1].strip().lower()
                if cand in ("auto", "always", "never"):
                    screen_mode = cand  # type: ignore[assignment]
                    print(f"截屏模式已切换为: {screen_mode}")
                else:
                    print("无效模式，请使用 auto | always | never")
                continue
            if low in ("/state", "state"):
                try:
                    _, frame = await resolve_game_and_frame()
                    _print_frame_summary(frame)
                except Exception as exc:
                    print(f"[state error] {exc}")
                continue
            if low in ("/reset", "reset"):
                if args.server:
                    async with client_session() as session:
                        await session.post(
                            args.server.rstrip("/") + "/api/v1/guide/reset",
                            json={"session_id": session_id},
                        )
                elif agent is not None:
                    agent.reset_session(session_id)
                print(f"已重置会话记忆: {session_id}")
                continue

            if cmd.lower() in ("screen", "/screen"):
                await ask_once(question.strip() or default_screen_q, level=hint_level, mode="always")
                continue
            if cmd.lower() in ("/img", "/correct"):
                is_image = cmd.lower() == "/img"
                argument, sep, query = question.partition("|")
                if not sep:
                    print("用法: /img <图片路径> | <问题>" if is_image else "用法: /correct <纠偏说明> | <问题>")
                    continue
                await ask_once(
                    query.strip(), level=hint_level, mode="always" if is_image else screen_mode,
                    image_path=argument.strip() if is_image else None,
                    correction=None if is_image else argument.strip(),
                )
                continue

            await ask_once(line, level=hint_level, mode=screen_mode)
    finally:
        if agent is not None:
            await agent.llm_client.aclose()
        if log_task is not None:
            log_task.cancel()
            try:
                await log_task
            except asyncio.CancelledError:
                pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Game-agnostic Seamless Gaming Guide interactive CLI")
    parser.add_argument("--game", default=None, help="Game ID (e.g. discovered from games/*)")
    parser.add_argument("--server", default=None, help="Unified server base URL (e.g. http://127.0.0.1:17890)")
    parser.add_argument("--telemetry-file", type=Path, default=None, help="Optional local telemetry JSON file")
    parser.add_argument("--hint-level", choices=("direction", "approach", "walkthrough"), default="direction")
    parser.add_argument("--screen-mode", choices=("auto", "always", "never"), default="auto")
    parser.add_argument("--session-id", default=None, help="Optional conversation session ID")
    parser.add_argument("--push-to-hud", action="store_true", help="Broadcast answer as hud_hint on server WS")
    parser.add_argument("--player-correction", default=None, help="Optional player correction for --once")
    parser.add_argument("--image-path", default=None, help="Optional local image path for --once")
    parser.add_argument("--once", default=None, help="Run a single question and exit")
    args = parser.parse_args()
    asyncio.run(_run_cli(args))


if __name__ == "__main__":
    main()
