"""Connect the SR2 plugin to the shared telemetry service on Windows."""
from __future__ import annotations

import argparse
import asyncio
import sqlite3
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from jsonschema import ValidationError
from pydantic import ValidationError as ModelError

from core.server import HUB_KEY, create_app
from games.slime_rancher2.adapter import SlimeRancher2Adapter
from games.slime_rancher2.guide import catalog_entry, search
from games.slime_rancher2.map_data import OVERWORLD_REGIONS, REGIONS, RUNTIME, current_region, direction_map, guide_map, load_calibrated_map, map_paths, player_map
from games.slime_rancher2.pods import PROGRESS_PATH, PodProgress, active_profile, nearby_pods, profile_name

ADAPTER = SlimeRancher2Adapter()
MAX_AGE = 2.0
PROTOTYPE_STATE = "http://127.0.0.1:43127/v1/state"


def fresh(timestamp: str) -> bool:
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(timestamp)).total_seconds()
    except (TypeError, ValueError):
        return False
    return -MAX_AGE <= age <= MAX_AGE


def create_sr2_app(
    *, relay: bool = True, maps_dir: Path = RUNTIME, progress_path: Path = PROGRESS_PATH,
) -> web.Application:
    app = create_app()
    hub = app[HUB_KEY]
    pod_progress = PodProgress(progress_path)

    async def ingest(raw: dict) -> None:
        frame = ADAPTER.from_plugin(raw)
        previous = hub.latest_frames.get(ADAPTER.game_id)
        if previous is None or not fresh(previous.timestamp) or frame.timestamp > previous.timestamp:
            await hub.ingest(frame)

    async def relay_prototype(_app: web.Application) -> AsyncIterator[None]:
        async def run() -> None:
            async with ClientSession(timeout=ClientTimeout(total=0.8)) as client:
                while True:
                    try:
                        async with client.get(PROTOTYPE_STATE) as response:
                            response.raise_for_status()
                            state = await response.json()
                        if isinstance(state, dict) and state.get("stale") is False and isinstance(state.get("telemetry"), dict):
                            await ingest(state["telemetry"])
                    except (ClientError, TimeoutError, ValueError, ValidationError, ModelError):
                        pass
                    await asyncio.sleep(0.25)

        task = asyncio.create_task(run())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def handle_snapshot(request: web.Request) -> web.Response:
        body = await request.read()
        if len(body) > 262144:
            raise web.HTTPRequestEntityTooLarge(max_size=262144, actual_size=len(body))
        try:
            await ingest(await request.json())
        except (ValueError, ValidationError, ModelError) as exc:
            return web.json_response({"error": str(exc)}, status=422)
        return web.json_response({"ok": True})

    def live_frame():
        frame = hub.latest_frames.get(ADAPTER.game_id)
        return frame if frame and fresh(frame.timestamp) else None

    async def handle_state(_request: web.Request) -> web.Response:
        active = live_frame()
        region = current_region(active)
        return web.json_response({
            "live": active is not None,
            "frame": active.model_dump(mode="json") if active else None,
            **({"region": REGIONS[region]["name"]} if region else {}),
        })

    async def handle_search(request: web.Request) -> web.Response:
        query = request.query.get("q", "").strip()
        intent = request.query.get("intent", "any")
        level = request.query.get("level", "direction")
        if len(query) > 120 or intent not in {"any", "resource", "recipe", "goal"} or level not in {
            "direction", "approach", "walkthrough"
        }:
            return web.json_response({"error": "Invalid query, intent or level"}, status=400)
        frame = live_frame()
        extensions = frame.extensions if frame else None
        slots = (extensions or {}).get("vacpack_slots")
        if not isinstance(slots, list) or not all(
            isinstance(slot, dict) and type(slot.get("count")) is int and slot["count"] >= 0
            and (slot.get("itemId") is None or isinstance(slot["itemId"], str))
            for slot in slots
        ):
            slots = None
        entry_id = request.query.get("entry")
        if entry_id and not query:
            entry = catalog_entry(entry_id)
            query = entry["name"] if entry else ""
        confirmed = request.query.get("confirmed") == "1" and entry_id is not None
        return web.json_response({"results": search(query, intent, level, slots, entry_id, confirmed)})

    async def handle_map(request: web.Request) -> web.Response:
        entry = catalog_entry(request.match_info["entry_id"])
        level = request.query.get("level", "direction")
        if not entry or level not in {"direction", "approach", "walkthrough"}:
            raise web.HTTPNotFound()
        if entry.get("confirmation") and request.query.get("confirmed") != "1":
            return web.json_response({"map": None})
        data = await asyncio.to_thread(guide_map, entry.get("map_targets", []), level, live_frame(), maps_dir)
        return web.json_response({"map": data})

    async def handle_current_map(_request: web.Request) -> web.Response:
        active = current_region(live_frame())
        world_survey, world_image = map_paths(maps_dir, "conservatory")
        map_region = "conservatory" if active in OVERWORLD_REGIONS and world_survey.exists() and world_image.exists() else None
        data = await asyncio.to_thread(player_map, live_frame(), maps_dir, map_region=map_region)
        if data["status"] != "ready" and active in OVERWORLD_REGIONS - {"conservatory", "rainbow-fields"}:
            data = direction_map(live_frame())
        return web.json_response({"map": data}, headers={"Cache-Control": "no-store"})

    async def handle_pods(request: web.Request) -> web.Response:
        try:
            profile = profile_name(request.query.get("profile", "默认存档"))
            result = await asyncio.to_thread(
                nearby_pods, live_frame(), maps_dir, pod_progress, profile,
                request.query.get("level", "direction"),
                request.query.get("pod") or None,
                request.query.get("include_opened") == "1",
            )
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)
        except (OSError, sqlite3.Error):
            return web.json_response({"error": "本地藏宝球进度暂不可用，请稍后重试。"}, status=503)
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def handle_pod_progress(request: web.Request) -> web.Response:
        if request.content_length is not None and request.content_length > 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=1024, actual_size=request.content_length)
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("Expected a progress object")
            profile = profile_name(payload.get("profile", "默认存档")) if isinstance(
                payload.get("profile", "默认存档"), str
            ) else None
            if profile is None:
                raise ValueError("Invalid profile")
            effective_profile = active_profile(live_frame(), profile)
            if profile != effective_profile:
                return web.json_response({"error": "游戏存档已切换，请刷新后重试。"}, status=409)
            if payload.get("reset") is True:
                await asyncio.to_thread(pod_progress.clear, profile, request.match_info["pod_id"])
            else:
                await asyncio.to_thread(
                    pod_progress.set, profile, request.match_info["pod_id"], payload.get("opened"),
                )
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)
        except (OSError, sqlite3.Error):
            return web.json_response({"error": "进度保存失败，请重试。"}, status=503)
        return web.json_response({"ok": True, "profile": profile})

    async def handle_map_image(request: web.Request) -> web.StreamResponse:
        region = request.match_info["region"]
        active = current_region(live_frame())
        if region != active and not (region == "conservatory" and active in OVERWORLD_REGIONS):
            raise web.HTTPNotFound()
        _, path = map_paths(maps_dir, region)
        try:
            survey, _ = await asyncio.to_thread(load_calibrated_map, maps_dir, region)
        except (OSError, ValueError):
            raise web.HTTPNotFound()
        if request.query.get("revision") != survey.image_sha256:
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    async def handle_theme(_request: web.Request) -> web.Response:
        return web.FileResponse(Path(__file__).with_name("ui_theme.json"))

    if relay:
        app.cleanup_ctx.append(relay_prototype)
    app.add_routes([
        web.post("/v1/snapshot", handle_snapshot),
        web.get("/sr2/state", handle_state),
        web.get("/sr2/search", handle_search),
        web.get("/sr2/map/current", handle_current_map),
        web.get("/sr2/pods", handle_pods),
        web.post("/sr2/pods/{pod_id}/progress", handle_pod_progress),
        web.get("/sr2/map/{entry_id}", handle_map),
        web.get("/sr2/maps/{region}", handle_map_image),
        web.get("/sr2/theme", handle_theme),
    ])
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="SR2 assistant and shared telemetry service")
    parser.add_argument("--port", type=int, default=43128)
    parser.add_argument("--direct", action="store_true", help="Receive plugin snapshots directly on 43127")
    args = parser.parse_args()
    port = 43127 if args.direct else args.port
    if port == 43127 and not args.direct:
        parser.error("Use --direct to listen on the plugin port")
    web.run_app(create_sr2_app(relay=not args.direct), host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
