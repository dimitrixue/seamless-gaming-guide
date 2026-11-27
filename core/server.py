from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
from jsonschema import ValidationError as JsonSchemaValidationError
from pydantic import ValidationError as PydanticValidationError

from core.adapter_base import GAMES_DIR, discover_manifests
from core.knowledge import FileKnowledgeEngine
from core.models import HudHint, load_telemetry_schema, validate_telemetry_dict
from core.state_hub import StateHub


HUB_KEY = web.AppKey("hub", StateHub)
GAMES_DIR_KEY = web.AppKey("games_dir", Path)
KNOWLEDGE_KEY = web.AppKey("knowledge", FileKnowledgeEngine)


def create_app(hub: StateHub | None = None, games_dir: Path | None = None) -> web.Application:
    app = web.Application()
    state_hub = hub or StateHub()
    resolved_games_dir = games_dir or GAMES_DIR
    knowledge_engine = FileKnowledgeEngine(games_dir=resolved_games_dir)
    app[HUB_KEY] = state_hub
    app[GAMES_DIR_KEY] = resolved_games_dir
    app[KNOWLEDGE_KEY] = knowledge_engine

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response(state_hub.health_snapshot())

    async def handle_games(_request: web.Request) -> web.Response:
        return web.json_response({"games": discover_manifests(resolved_games_dir)})

    async def handle_schema(_request: web.Request) -> web.Response:
        return web.json_response(load_telemetry_schema())

    async def handle_post_telemetry(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid_json: {exc}"}, status=400)
        try:
            frame = validate_telemetry_dict(payload)
        except (JsonSchemaValidationError, PydanticValidationError) as exc:
            return web.json_response({"error": f"validation_failed: {exc}"}, status=422)

        events = await state_hub.ingest(frame)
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
        except Exception as exc:
            return web.json_response({"error": f"invalid_json: {exc}"}, status=400)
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

    async def handle_ws_ingest(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    payload = json.loads(msg.data)
                    frame = validate_telemetry_dict(payload)
                    events = await state_hub.ingest(frame)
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
            web.get("/api/v1/events", handle_get_events),
            web.post("/api/v1/hud/hint", handle_post_hud_hint),
            web.get("/api/v1/context/{game_id}", handle_get_context),
            web.post("/api/v1/guide/query", handle_guide_query),
            web.get("/ws/ingest", handle_ws_ingest),
            web.get("/ws/stream", handle_ws_stream),
        ]
    )
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Seamless Gaming Guide unified telemetry server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=17890)
    args = parser.parse_args()
    app = create_app()
    web.run_app(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
