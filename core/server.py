from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

from aiohttp import WSMsgType, web
from jsonschema import ValidationError as JsonSchemaValidationError
from pydantic import ValidationError as PydanticValidationError

from core.adapter_base import GAMES_DIR, discover_manifests, discover_push_adapters
from core.discovery import DiscoveryRecorder
from core.guide_agent import GuideContextChanged, LlmGuideAgent
from core.interfaces import GuideRequest, LocalAdvisory, guide_scope, safe_print
from core.knowledge import FileKnowledgeEngine
from core.llm_client import OpenAICompatibleLlmClient, load_llm_config
from core.models import HudHint, TelemetryFrame, load_telemetry_schema, validate_telemetry_dict
from core.screen_capture import ScreenCaptureService
from core.state_hub import StateHub
from core.voice import voice_socket


HUB_KEY = web.AppKey("hub", StateHub)
GAMES_DIR_KEY = web.AppKey("games_dir", Path)
KNOWLEDGE_KEY = web.AppKey("knowledge", FileKnowledgeEngine)
SCREEN_CAPTURE_KEY = web.AppKey("screen_capture", ScreenCaptureService)
GUIDE_AGENT_KEY = web.AppKey("guide_agent", LlmGuideAgent)
DISCOVERY_KEY = web.AppKey("discovery", DiscoveryRecorder)


def create_app(
    hub: StateHub | None = None,
    games_dir: Path | None = None,
    guide_agent: LlmGuideAgent | None = None,
    screen_capture: ScreenCaptureService | None = None,
    discovery_dir: Path | None = None,
) -> web.Application:
    app = web.Application()
    state_hub = hub or StateHub()
    resolved_games_dir = games_dir or GAMES_DIR
    knowledge_engine = FileKnowledgeEngine(games_dir=resolved_games_dir)
    push_adapters = discover_push_adapters(resolved_games_dir)
    if screen_capture is None or guide_agent is None:
        llm_client = OpenAICompatibleLlmClient(load_llm_config())
        screen_service = screen_capture or ScreenCaptureService(
            games_dir=resolved_games_dir,
            llm_client=llm_client,
        )
        agent = guide_agent or LlmGuideAgent(
            knowledge_engine=knowledge_engine,
            llm_client=llm_client,
            screen_capture=screen_service,
            adapters=push_adapters,
        )
    else:
        screen_service = screen_capture
        agent = guide_agent

    app[HUB_KEY] = state_hub
    app[GAMES_DIR_KEY] = resolved_games_dir
    app[KNOWLEDGE_KEY] = knowledge_engine
    app[SCREEN_CAPTURE_KEY] = screen_service
    app[GUIDE_AGENT_KEY] = agent

    async def _close_llm_client(_app: web.Application) -> None:
        if hasattr(agent.llm_client, "aclose"):
            try:
                await agent.llm_client.aclose()
            except Exception:
                pass

    app.on_cleanup.append(_close_llm_client)
    discovery: DiscoveryRecorder | None = None
    if discovery_dir is not None:
        discovery = DiscoveryRecorder(discovery_dir)
        app[DISCOVERY_KEY] = discovery

        async def _flush_discovery_on_cleanup(_app: web.Application) -> None:
            try:
                discovery.flush(force=True)
            except Exception:
                pass

        app.on_cleanup.append(_flush_discovery_on_cleanup)

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response(state_hub.health_snapshot())

    async def handle_games(_request: web.Request) -> web.Response:
        return web.json_response({"games": discover_manifests(resolved_games_dir)})

    async def handle_schema(_request: web.Request) -> web.Response:
        return web.json_response(load_telemetry_schema())

    def _record_discovery(frame: Any) -> None:
        if discovery is None:
            return
        try:
            for msg in discovery.record(frame):
                safe_print(f"[discovery] {msg}", flush=True)
        except Exception:
            pass

    def _adapt_telemetry(payload: Any) -> TelemetryFrame:
        game_id = payload.get("adapter_game_id") if isinstance(payload, dict) else None
        if game_id is None:
            return validate_telemetry_dict(payload)
        adapter = push_adapters.get(game_id) if isinstance(game_id, str) else None
        raw = payload.get("raw")
        if adapter is None or not isinstance(raw, dict):
            raise ValueError("Raw telemetry requires a registered adapter and a raw object")
        frame = adapter.transform(raw)
        if frame.game_id != game_id:
            raise ValueError("Adapter returned telemetry for a different game")
        advisory = adapter.build_local_advisory(frame)
        if advisory is not None:
            frame.extensions = {
                **(frame.extensions or {}),
                "local_advisory": advisory.model_dump(exclude_none=True),
            }
        return validate_telemetry_dict(frame.model_dump(mode="json"))

    async def _ingest(frame: TelemetryFrame) -> list[dict[str, Any]]:
        adapter = push_adapters.get(frame.game_id)
        if adapter is not None:
            adapter.observe_frame(frame)
        agent.observe_frame(frame)
        current = LocalAdvisory.from_frame(frame)
        previous = LocalAdvisory.from_frame(state_hub.latest_frames.get(frame.game_id))
        events = await state_hub.ingest(frame)
        _record_discovery(frame)
        if current and current.reminder and (previous is None or current.reminder != previous.reminder):
            hint = HudHint(
                game_id=frame.game_id,
                title=current.reminder_title or current.title,
                body=current.reminder,
                ttl_sec=10,
                kind=current.reminder_kind,
            )
            await state_hub.publish_hud_hint(hint.model_dump(mode="json"))
        return events

    def _live_guide_frame(
        game_id: str,
        *,
        allow_paused_scope: str | None = None,
    ) -> TelemetryFrame | None:
        if game_id in push_adapters and not state_hub.frame_is_recent(game_id):
            cached = state_hub.latest_frames.get(game_id)
            if (
                allow_paused_scope
                and cached is not None
                and state_hub.frame_is_recent(game_id, max_age_sec=45.0)
                and guide_scope(cached) == allow_paused_scope
            ):
                return cached
            return None
        return state_hub.latest_frames.get(game_id)

    async def _run_guide(payload, guide_req, frame, operation):
        # Check both sides of the await. A queued client request can already
        # belong to a previous save, even before the model starts.
        scope = guide_scope(frame)
        raw_scope = payload.get("guide_scope")
        has_nonempty_scope = isinstance(raw_scope, str) and bool(raw_scope.strip())
        if has_nonempty_scope and raw_scope != scope:
            raise GuideContextChanged()
        result = await operation(guide_req, frame)
        post_frame = _live_guide_frame(guide_req.game_id, allow_paused_scope=scope)
        if scope != guide_scope(post_frame):
            raise GuideContextChanged()
        return result

    def _context_changed() -> web.Response:
        return web.json_response({"error": "游戏进度已变化，请重新提问。", "code": "guide_context_changed"}, status=409)

    async def handle_post_telemetry(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid_json: {exc}"}, status=400)
        try:
            frame = _adapt_telemetry(payload)
        except (JsonSchemaValidationError, PydanticValidationError, ValueError, TypeError, OverflowError) as exc:
            return web.json_response({"error": f"validation_failed: {exc}"}, status=422)

        events = await _ingest(frame)
        return web.json_response(
            {
                "ok": True,
                "game_id": frame.game_id,
                "events_emitted": len(events),
            }
        )

    async def handle_get_state(request: web.Request) -> web.Response:
        active_id = state_hub.active_game_id
        active_frame = state_hub.latest_frames.get(active_id) if active_id else None
        all_games = {
            gid: frame.model_dump(mode="json")
            for gid, frame in state_hub.latest_frames.items()
        }
        return web.json_response(
            {
                "active_game_id": active_id,
                "active_state": active_frame.model_dump(mode="json") if active_frame else None,
                "games": all_games,
            }
        )

    async def handle_get_game_state(request: web.Request) -> web.Response:
        game_id = request.match_info["game_id"]
        frame = state_hub.latest_frames.get(game_id)
        if frame is None:
            return web.json_response({"error": f"game_not_found: {game_id}"}, status=404)
        return web.json_response(frame.model_dump(mode="json"))

    async def handle_get_discovery(request: web.Request) -> web.Response:
        if discovery is None:
            return web.json_response({"error": "discovery_disabled"}, status=404)
        game_id = request.match_info["game_id"]
        snap = discovery.snapshot(game_id)
        if not snap:
            return web.json_response({"error": f"discovery_not_found: {game_id}"}, status=404)
        return web.json_response(snap)

    async def handle_get_events(request: web.Request) -> web.Response:
        game_id = request.rel_url.query.get("game_id")
        raw_limit = request.rel_url.query.get("limit", "50")
        try:
            limit = max(1, min(500, int(raw_limit)))
        except ValueError:
            limit = 50
        return web.json_response({"events": state_hub.get_events(game_id=game_id, limit=limit)})

    async def handle_post_hud_hint(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid_json: {exc}"}, status=400)
        try:
            hint = HudHint.model_validate(payload)
        except PydanticValidationError as exc:
            return web.json_response({"error": f"validation_failed: {exc}"}, status=422)

        hint_dict = hint.model_dump(mode="json")
        await state_hub.publish_hud_hint(hint_dict)
        return web.json_response({"ok": True, "hint": hint_dict})

    async def handle_get_context(request: web.Request) -> web.Response:
        game_id = request.match_info["game_id"]
        frame = _live_guide_frame(game_id)
        if frame is None:
            return web.json_response({"error": f"game_not_found: {game_id}"}, status=404)
        query = request.rel_url.query.get("query", "")
        hint_level = request.rel_url.query.get("hint_level", "direction")
        if hint_level not in ("direction", "approach", "walkthrough"):
            return web.json_response({"error": f"invalid_hint_level: {hint_level}"}, status=400)
        return web.json_response(knowledge_engine.build_context(frame, query=query, hint_level=hint_level))

    async def handle_guide_query(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid_json: {exc}"}, status=400)
        game_id = payload.get("game_id") or state_hub.active_game_id
        if not game_id:
            return web.json_response({"error": "missing_game_id_and_no_active_game"}, status=400)
        frame = _live_guide_frame(game_id)
        if frame is None:
            return web.json_response({"error": f"game_not_found: {game_id}"}, status=404)
        query = str(payload.get("query") or "")
        hint_level = payload.get("hint_level") or "direction"
        if hint_level not in ("direction", "approach", "walkthrough"):
            return web.json_response({"error": f"invalid_hint_level: {hint_level}"}, status=400)
        result = knowledge_engine.build_context(frame, query=query, hint_level=hint_level)
        if payload.get("push_to_hud") and result.get("suggested_hud_hint"):
            await state_hub.publish_hud_hint(result["suggested_hud_hint"])
        return web.json_response(result)

    async def handle_guide_ask(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid_json: {exc}"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)

        game_id = payload.get("game_id") or state_hub.active_game_id
        if not game_id:
            return web.json_response({"error": "missing_game_id_and_no_active_game"}, status=400)

        question = str(payload.get("question") or "").strip()
        if not question:
            return web.json_response({"error": "missing_question"}, status=400)

        hint_level = payload.get("hint_level") or "direction"
        if hint_level not in ("direction", "approach", "walkthrough"):
            return web.json_response({"error": f"invalid_hint_level: {hint_level}"}, status=400)

        screen_mode = payload.get("screen_mode") or "auto"
        if screen_mode not in ("auto", "always", "never"):
            return web.json_response({"error": f"invalid_screen_mode: {screen_mode}"}, status=400)

        include_screen_raw = payload.get("include_screen")
        include_screen: bool | None = (
            bool(include_screen_raw) if include_screen_raw is not None else None
        )

        raw_scope = payload.get("guide_scope")
        paused_scope = raw_scope if isinstance(raw_scope, str) and raw_scope.strip() else None

        def _latest_ask_frame() -> TelemetryFrame | None:
            return _live_guide_frame(str(game_id), allow_paused_scope=paused_scope)

        frame = _latest_ask_frame()
        guide_req = GuideRequest(
            game_id=str(game_id),
            question=question,
            hint_level=hint_level,
            player_correction=payload.get("player_correction"),
            include_screen=include_screen,
            screen_mode=screen_mode,
            image_path=payload.get("image_path"),
            image_base64=payload.get("image_base64"),
            session_id=payload.get("session_id"),
            push_to_hud=bool(payload.get("push_to_hud")),
            expected_guide_scope=raw_scope if isinstance(raw_scope, str) else None,
        )
        try:
            answer = await _run_guide(
                payload,
                guide_req,
                frame,
                lambda req, fr: agent.ask(req, fr, frame_provider=_latest_ask_frame),
            )
        except GuideContextChanged:
            return _context_changed()
        if guide_req.push_to_hud:
            await state_hub.publish_hud_hint(answer.hud_hint.model_dump(mode="json"))

        log_entry = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": str(payload.get("source") or "api"),
            "game_id": answer.game_id,
            "hint_level": answer.hint_level,
            "title": answer.hud_hint.title,
            "body": answer.hud_hint.body,
            "direction_deg": answer.hud_hint.direction_deg,
            "used_screen": answer.used_screen,
            "screen_trigger_reason": answer.screen_trigger_reason,
            "capture_path": (answer.capture_info or {}).get("saved_path"),
            "latency_ms": (answer.llm_metrics or {}).get("latency_ms"),
            "total_tokens": (answer.llm_metrics or {}).get("total_tokens"),
            "zone_display_name": (answer.context_summary or {}).get("zone_display_name"),
            "enemy_tactics": [e.model_dump(mode="json") for e in answer.enemy_tactics],
            "cached": False,
        }
        safe_print(
            f"[guide] source={log_entry['source']} level={log_entry['hint_level']} "
            f"used_screen={log_entry['used_screen']} title={log_entry['title']!r} "
            f"latency={log_entry['latency_ms']}ms tokens={log_entry['total_tokens']}",
            flush=True,
        )
        await state_hub.publish_guide_log(log_entry)
        return web.json_response(answer.model_dump(mode="json"))

    async def handle_guide_progressive(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid_json: {exc}"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)

        game_id = payload.get("game_id") or state_hub.active_game_id
        if not game_id:
            return web.json_response({"error": "missing_game_id_and_no_active_game"}, status=400)

        question = str(
            payload.get("question")
            or "结合当前实时遥测与进度上下文，给出当前阶段由浅入深的 L1 方向、L2 思路与 L3 分步指引。"
        ).strip()
        screen_mode = payload.get("screen_mode") or "auto"
        if screen_mode not in ("auto", "always", "never"):
            return web.json_response({"error": f"invalid_screen_mode: {screen_mode}"}, status=400)

        include_screen_raw = payload.get("include_screen")
        include_screen: bool | None = (
            bool(include_screen_raw) if include_screen_raw is not None else None
        )

        raw_scope = payload.get("guide_scope")
        frame = _live_guide_frame(
            str(game_id),
            allow_paused_scope=raw_scope if isinstance(raw_scope, str) else None,
        )
        guide_req = GuideRequest(
            game_id=str(game_id),
            question=question,
            hint_level="direction",
            player_correction=payload.get("player_correction"),
            include_screen=include_screen,
            screen_mode=screen_mode,
            image_path=payload.get("image_path"),
            image_base64=payload.get("image_base64"),
            session_id=payload.get("session_id"),
            push_to_hud=False,
        )
        try:
            bundle = await _run_guide(payload, guide_req, frame, agent.ask_progressive_bundle)
        except GuideContextChanged:
            return _context_changed()
        l1 = bundle.tiers["direction"]
        log_entry = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": str(payload.get("source") or "hud_hotkey"),
            "game_id": bundle.game_id,
            "hint_level": "direction",
            "title": l1.hud_hint.title,
            "body": l1.hud_hint.body,
            "direction_deg": l1.hud_hint.direction_deg,
            "used_screen": bundle.used_screen,
            "screen_trigger_reason": bundle.screen_trigger_reason,
            "capture_path": (bundle.capture_info or {}).get("saved_path"),
            "latency_ms": (bundle.llm_metrics or {}).get("latency_ms"),
            "total_tokens": (bundle.llm_metrics or {}).get("total_tokens"),
            "zone_display_name": (bundle.context_summary or {}).get("zone_display_name"),
            "enemy_tactics": [e.model_dump(mode="json") for e in l1.enemy_tactics],
            "cached": False,
        }
        fallback_note = f" fallback={bundle.fallback_reason}" if bundle.fallback_used else ""
        safe_print(
            f"[guide_bundle] source={log_entry['source']} used_screen={log_entry['used_screen']} "
            f"title={log_entry['title']!r} latency={log_entry['latency_ms']}ms "
            f"tokens={log_entry['total_tokens']} capture={log_entry['capture_path']}{fallback_note}",
            flush=True,
        )
        await state_hub.publish_guide_log(log_entry)
        return web.json_response(bundle.model_dump(mode="json"))

    async def handle_guide_log(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid_json: {exc}"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        entry = {
            "timestamp": payload.get("timestamp") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": str(payload.get("source") or "hud_hotkey"),
            "game_id": str(payload.get("game_id") or state_hub.active_game_id or ""),
            "hint_level": str(payload.get("hint_level") or "direction"),
            "title": str(payload.get("title") or ""),
            "body": str(payload.get("body") or ""),
            "direction_deg": payload.get("direction_deg"),
            "used_screen": bool(payload.get("used_screen", False)),
            "screen_trigger_reason": payload.get("screen_trigger_reason"),
            "capture_path": payload.get("capture_path"),
            "latency_ms": payload.get("latency_ms", 0),
            "total_tokens": payload.get("total_tokens", 0),
            "zone_display_name": payload.get("zone_display_name"),
            "enemy_tactics": payload.get("enemy_tactics") or [],
            "cached": bool(payload.get("cached", True)),
        }
        safe_print(
            f"[guide_log] source={entry['source']} level={entry['hint_level']} "
            f"cached={entry['cached']} title={entry['title']!r}",
            flush=True,
        )
        await state_hub.publish_guide_log(entry)
        return web.json_response({"ok": True})

    async def handle_guide_reset(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        session_id = str(payload.get("session_id") or payload.get("game_id") or state_hub.active_game_id or "default")
        agent.reset_session(session_id)
        return web.json_response({"ok": True, "session_id": session_id})

    async def handle_screen_capture(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        game_id = str(payload.get("game_id") or state_hub.active_game_id or "default")
        include_base64 = bool(payload.get("include_base64", False))
        captured = await asyncio.to_thread(
            screen_service.capture,
            game_id,
            image_path=payload.get("image_path"),
            image_base64=payload.get("image_base64"),
            save=bool(payload.get("save", True)),
        )
        data = captured.model_dump(mode="json")
        if not include_base64:
            data.pop("image_base64", None)
        return web.json_response(data)

    async def handle_ws_ingest(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    payload = json.loads(msg.data)
                    frame = _adapt_telemetry(payload)
                    events = await _ingest(frame)
                    await ws.send_json({"ok": True, "game_id": frame.game_id, "events_emitted": len(events)})
                except Exception as exc:
                    await ws.send_json({"ok": False, "error": str(exc)})
            elif msg.type == WSMsgType.ERROR:
                break
        return ws

    async def handle_ws_stream(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        filter_game = request.rel_url.query.get("game_id")

        async def push(message: dict[str, Any]) -> None:
            payload = message.get("payload")
            if filter_game and isinstance(payload, dict) and payload.get("game_id") != filter_game:
                return
            await ws.send_json(message)

        state_hub.subscribe(push)
        try:
            if state_hub.active_game_id:
                active = _live_guide_frame(state_hub.active_game_id)
                if active and (not filter_game or active.game_id == filter_game):
                    await ws.send_json({"type": "telemetry", "payload": active.model_dump(mode="json")})
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            state_hub.unsubscribe(push)
        return ws

    app.add_routes(
        [
            web.get("/health", handle_health),
            web.get("/api/v1/games", handle_games),
            web.get("/api/v1/schema", handle_schema),
            web.post("/api/v1/telemetry", handle_post_telemetry),
            web.get("/api/v1/state", handle_get_state),
            web.get("/api/v1/state/{game_id}", handle_get_game_state),
            web.get("/api/v1/discovery/{game_id}", handle_get_discovery),
            web.get("/api/v1/events", handle_get_events),
            web.post("/api/v1/hud/hint", handle_post_hud_hint),
            web.get("/api/v1/context/{game_id}", handle_get_context),
            web.post("/api/v1/guide/query", handle_guide_query),
            web.post("/api/v1/guide/ask", handle_guide_ask),
            web.post("/api/v1/guide/progressive", handle_guide_progressive),
            web.post("/api/v1/guide/log", handle_guide_log),
            web.post("/api/v1/guide/reset", handle_guide_reset),
            web.post("/api/v1/screen/capture", handle_screen_capture),
            web.get("/ws/ingest", handle_ws_ingest),
            web.get("/ws/stream", handle_ws_stream),
            web.get("/ws/voice", voice_socket),
        ]
    )
    return app


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Seamless Gaming Guide unified telemetry server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=17890)
    parser.add_argument(
        "--discovery-dir",
        type=Path,
        default=repo_root / "data" / "runtime" / "discovery",
        help="Directory for cross-session telemetry discovery JSON files",
    )
    parser.add_argument(
        "--no-discovery",
        action="store_true",
        help="Disable telemetry discovery recording",
    )
    args = parser.parse_args()
    app = create_app(discovery_dir=None if args.no_discovery else args.discovery_dir)
    web.run_app(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
