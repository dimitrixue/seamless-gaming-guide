from __future__ import annotations
import argparse
import asyncio
import time
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
from jsonschema import ValidationError as JsonSchemaValidationError
from pydantic import ValidationError as PydanticValidationError

from core.runtime_paths import ROOT
from core.adapter_base import (
    GAMES_DIR,
    BaseGameAdapter,
    discover_manifests,
    discover_poll_adapters,
    discover_push_adapters,
)
from core.discovery import DiscoveryRecorder
from core.guide_agent import GuideContextChanged, LlmGuideAgent
from core.interfaces import DEFAULT_PROGRESSIVE_QUESTION, GuideRequest, LocalAdvisory as FrameLocalAdvisory, guide_scope, safe_print
from core.knowledge import FileKnowledgeEngine
from core.llm_client import OpenAICompatibleLlmClient
from core.models import HudHint, TelemetryFrame, load_telemetry_schema, validate_telemetry_dict
from core.screen_capture import ScreenCaptureService
from core.state_hub import StateHub
from core.voice import fresh_frame, voice_socket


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
    enable_poll_adapters: bool = False,
    external_poll_games: tuple[str, ...] = (),
) -> web.Application:
    app = web.Application(client_max_size=2 * 1024 * 1024)
    state_hub = hub or StateHub()
    resolved_games_dir = games_dir or GAMES_DIR
    knowledge_engine = FileKnowledgeEngine(games_dir=resolved_games_dir)
    push_adapters = discover_push_adapters(resolved_games_dir)
    poll_adapters = discover_poll_adapters(resolved_games_dir) if enable_poll_adapters else {}
    for gid in external_poll_games:
        poll_adapters.pop(gid, None)
    if screen_capture is None or guide_agent is None:
        llm_client = OpenAICompatibleLlmClient()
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
        if push_adapters and hasattr(agent, "adapters") and not agent.adapters:
            agent.adapters.update(push_adapters)

    async def close_clients(_app):
        clients = (getattr(agent, "llm_client", None), getattr(screen_service, "llm_client", None))
        for client in {c for c in clients if isinstance(c, OpenAICompatibleLlmClient)}:
            await client.aclose()
        guide_search = getattr(agent, "guide_search", None)
        if guide_search is not None and hasattr(guide_search, "close"):
            await guide_search.close()

    app.on_cleanup.append(close_clients)
    app[HUB_KEY] = state_hub
    app[GAMES_DIR_KEY] = resolved_games_dir
    app[KNOWLEDGE_KEY] = knowledge_engine
    app[SCREEN_CAPTURE_KEY] = screen_service
    app[GUIDE_AGENT_KEY] = agent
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

    started = time.monotonic()

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                **state_hub.health_snapshot(),
                "poll_games": sorted(poll_adapters),
                "external_poll_games": sorted(external_poll_games),
                "uptime_sec": int(time.monotonic() - started),
            }
        )

    async def handle_games(_request: web.Request) -> web.Response:
        return web.json_response({"games": discover_manifests(resolved_games_dir)})

    async def handle_schema(_request: web.Request) -> web.Response:
        return web.json_response(load_telemetry_schema())

    def _record_discovery(frame: Any) -> None:
        if discovery is None or (frame.source and frame.source.adapter == "demo_replay"):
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
        if hasattr(agent, "observe_frame"):
            agent.observe_frame(frame)
        current = FrameLocalAdvisory.from_frame(frame)
        previous = FrameLocalAdvisory.from_frame(state_hub.latest_frames.get(frame.game_id))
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

    def _live_guide_frame(game_id: str, *, allow_paused_scope: str | None = None) -> TelemetryFrame | None:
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

    async def handle_post_telemetry(request: web.Request) -> web.Response:
        raw_text = ""
        try:
            raw_text = await request.text()
            payload = json.loads(raw_text, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except web.HTTPException:
            raise
        except (ValueError, UnicodeError):
            payload = None
            for adapter in push_adapters.values():
                decoder = getattr(adapter, "decode_legacy_telemetry", None)
                if callable(decoder):
                    payload = decoder(raw_text)
                    if payload is not None:
                        break
            if payload is None:
                return web.json_response({"error": "invalid_json"}, status=400)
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
        except web.HTTPException:
            raise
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
        frame = state_hub.latest_frames.get(game_id)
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
        except web.HTTPException:
            raise
        except Exception as exc:
            return web.json_response({"error": f"invalid_json: {exc}"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        game_id = payload.get("game_id") or state_hub.active_game_id
        if not game_id:
            return web.json_response({"error": "missing_game_id_and_no_active_game"}, status=400)
        frame = state_hub.latest_frames.get(game_id)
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

    async def handle_voice(request: web.Request):
        return await voice_socket(request, state_hub, agent)

    async def handle_guide(request: web.Request, *, progressive: bool = False) -> web.Response:
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
        except Exception as exc:
            return web.json_response({"error": f"invalid_json: {exc}"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)

        game_id = payload.get("game_id") or state_hub.active_game_id
        if not game_id:
            return web.json_response({"error": "missing_game_id_and_no_active_game"}, status=400)
        question = str(payload.get("question") or "").strip()
        if progressive and not question:
            question = DEFAULT_PROGRESSIVE_QUESTION
        if not question:
            return web.json_response({"error": "missing_question"}, status=400)
        level = "direction" if progressive else payload.get("hint_level") or "direction"
        if level not in ("direction", "approach", "walkthrough"):
            return web.json_response({"error": f"invalid_hint_level: {level}"}, status=400)
        screen_mode = payload.get("screen_mode") or "auto"
        if screen_mode not in ("auto", "always", "never"):
            return web.json_response({"error": f"invalid_screen_mode: {screen_mode}"}, status=400)

        include = payload.get("include_screen")
        raw_scope = payload.get("guide_scope")
        paused_scope = raw_scope if isinstance(raw_scope, str) and raw_scope.strip() else None
        raw_question = str(payload.get("question") or "").strip()
        guide_req = GuideRequest(
            game_id=str(game_id),
            question=question,
            hint_level=level,
            player_correction=payload.get("player_correction"),
            include_screen=bool(include) if include is not None else None,
            screen_mode=screen_mode,
            image_path=payload.get("image_path"),
            image_base64=payload.get("image_base64"),
            session_id=payload.get("session_id"),
            push_to_hud=not progressive and bool(payload.get("push_to_hud")),
            expected_guide_scope=raw_scope if isinstance(raw_scope, str) else None,
            web_search=bool(payload.get("web_search", False)),
            default_navigation=progressive and (not raw_question or raw_question == DEFAULT_PROGRESSIVE_QUESTION),
        )
        frame = (
            state_hub.latest_frames.get(guide_req.game_id)
            if payload.get("source") == "desktop_wiki"
            else _live_guide_frame(guide_req.game_id, allow_paused_scope=paused_scope)
        )
        if not progressive and payload.get("source") == "desktop_wiki":
            from core.wiki import ask_wiki, library

            catalog = discover_manifests(resolved_games_dir)
            if guide_req.game_id not in catalog:
                return web.json_response({"error": "invalid_wiki_context"}, status=400)
            game_folder = Path(catalog[guide_req.game_id]["path"])
            spoiler_free = payload.get("spoiler_free", True) is not False
            chapter = payload.get("chapter")
            stages = library(game_folder)[2]
            if spoiler_free and (not fresh_frame(state_hub, guide_req.game_id)
                                 or (frame.source and frame.source.adapter == "demo_replay")):
                frame = None
            live_stage = frame.region.chapter if frame and frame.region else None
            if isinstance(live_stage, str) and live_stage.isdecimal():
                live_stage = int(live_stage)
            if chapter is None:
                chapter = live_stage if type(live_stage) is int else stages[0]
            if type(chapter) is not int:
                return web.json_response({"error": "invalid_wiki_context"}, status=400)
            if spoiler_free:
                ceiling = live_stage if type(live_stage) is int else stages[0]
                chapter = min(chapter, ceiling)
            exclude_questions = payload.get("exclude_questions")
            if not isinstance(exclude_questions, list):
                exclude_questions = []
            try:
                result = tier = await ask_wiki(
                    agent,
                    guide_req,
                    game_folder,
                    chapter,
                    local_only=payload.get("local_only") is True,
                    spoiler_free=spoiler_free,
                    exclude_questions=exclude_questions,
                )
            except ValueError:
                return web.json_response({"error": "invalid_chapter"}, status=400)
        else:
            scope = guide_scope(frame)
            if paused_scope and paused_scope != scope:
                return web.json_response(
                    {"error": "游戏进度已变化，请重新提问。", "code": "guide_context_changed"},
                    status=409,
                )
            try:
                if progressive:
                    result = await agent.ask_progressive_bundle(guide_req, frame)
                    tier = result.tiers["direction"]
                else:
                    result = tier = await agent.ask(
                        guide_req,
                        frame,
                        frame_provider=lambda: _live_guide_frame(guide_req.game_id, allow_paused_scope=paused_scope),
                    )
            except GuideContextChanged:
                return web.json_response(
                    {"error": "游戏进度已变化，请重新提问。", "code": "guide_context_changed"},
                    status=409,
                )
            if paused_scope is not None or scope is not None:
                post_frame = _live_guide_frame(guide_req.game_id, allow_paused_scope=scope)
                if scope != guide_scope(post_frame):
                    return web.json_response(
                        {"error": "游戏进度已变化，请重新提问。", "code": "guide_context_changed"},
                        status=409,
                    )
            if not progressive and guide_req.push_to_hud:
                await state_hub.publish_hud_hint(tier.hud_hint.model_dump(mode="json"))

        hint = tier.hud_hint
        source = str(payload.get("source") or ("hud_hotkey" if progressive else "api"))
        log_entry = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": source, "game_id": result.game_id, "hint_level": hint.hint_level,
            "title": hint.title, "body": hint.body, "direction_deg": hint.direction_deg,
            "used_screen": result.used_screen, "screen_trigger_reason": result.screen_trigger_reason,
            "capture_path": (result.capture_info or {}).get("saved_path"),
            "latency_ms": result.llm_metrics.get("latency_ms"),
            "total_tokens": result.llm_metrics.get("total_tokens"),
            "zone_display_name": result.context_summary.get("zone_display_name"),
            "enemy_tactics": [e.model_dump(mode="json") for e in tier.enemy_tactics],
            "cached": bool(result.llm_metrics.get("cache_hit")),
        }
        tag = "guide_bundle" if progressive else "guide"
        fallback = f" fallback={result.fallback_reason}" if result.fallback_used else ""
        safe_print(
            f"[{tag}] source={source} level={hint.hint_level} used_screen={result.used_screen} "
            f"title={hint.title!r} latency={result.llm_metrics.get('latency_ms', '-')}ms "
            f"tokens={log_entry['total_tokens']} capture={log_entry['capture_path']}{fallback}",
            flush=True,
        )
        await state_hub.publish_guide_log(log_entry)
        return web.json_response(result.model_dump(mode="json"))

    async def handle_guide_progressive(request: web.Request) -> web.Response:
        return await handle_guide(request, progressive=True)

    async def handle_guide_log(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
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
        except web.HTTPException:
            raise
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
        except web.HTTPException:
            raise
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
                active = state_hub.latest_frames.get(state_hub.active_game_id)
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
            web.get("/ws/voice", handle_voice),
            web.post("/api/v1/guide/ask", handle_guide),
            web.post("/api/v1/guide/progressive", handle_guide_progressive),
            web.post("/api/v1/guide/log", handle_guide_log),
            web.post("/api/v1/guide/reset", handle_guide_reset),
            web.post("/api/v1/screen/capture", handle_screen_capture),
            web.get("/ws/ingest", handle_ws_ingest),
            web.get("/ws/stream", handle_ws_stream),
        ]
    )
    from core.desktop_api import attach_desktop_api

    attach_desktop_api(
        app,
        state_hub=state_hub,
        agent=agent,
        games_dir=resolved_games_dir,
        started_mono=started,
    )

    if poll_adapters:
        poll_tasks: list[asyncio.Task[None]] = []

        async def _poll_adapter_loop(game_id: str, adapter: BaseGameAdapter, interval: float) -> None:
            last_sent: dict[str, Any] | None = None
            next_error_log = 0.0
            while True:
                try:
                    raw = await asyncio.to_thread(adapter.poll_raw)
                    if raw is not None and raw != last_sent:
                        frame = adapter.transform(raw)
                        if frame.game_id != game_id:
                            raise ValueError(f"Poll adapter returned telemetry for unexpected game '{frame.game_id}'")
                        advisory = adapter.build_local_advisory(frame)
                        if advisory is not None:
                            frame.extensions = {
                                **(frame.extensions or {}),
                                "local_advisory": advisory.model_dump(exclude_none=True),
                            }
                        validated = validate_telemetry_dict(frame.model_dump(mode="json"))
                        await _ingest(validated)
                        last_sent = raw
                except asyncio.CancelledError:
                    raise
                except (json.JSONDecodeError, FileNotFoundError):
                    pass
                except Exception as exc:
                    now_mono = time.monotonic()
                    if now_mono >= next_error_log:
                        safe_print(f"[poll:{game_id}] error: {str(exc)[:300]}", flush=True)
                        next_error_log = now_mono + 10.0
                await asyncio.sleep(interval)

        async def _start_poll_adapters(_app: web.Application) -> None:
            for gid, (adapter, interval) in poll_adapters.items():
                poll_tasks.append(
                    asyncio.create_task(_poll_adapter_loop(gid, adapter, interval), name=f"poll:{gid}")
                )

        async def _stop_poll_adapters(_app: web.Application) -> None:
            for task in poll_tasks:
                task.cancel()
            if poll_tasks:
                await asyncio.gather(*poll_tasks, return_exceptions=True)
            poll_tasks.clear()

        app.on_startup.append(_start_poll_adapters)
        app.on_cleanup.append(_stop_poll_adapters)

    return app


def main() -> None:
    repo_root = ROOT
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
    parser.add_argument("--external-poll-game", action="append", default=[],
                        help="Delegate this game's polling to a dedicated bridge")
    args = parser.parse_args()
    app = create_app(
        discovery_dir=None if args.no_discovery else args.discovery_dir,
        enable_poll_adapters=True,
        external_poll_games=tuple(args.external_poll_game),
    )
    web.run_app(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
