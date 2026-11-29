"""Connect the SR2 plugin to the shared telemetry service on Windows."""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from jsonschema import ValidationError
from pydantic import ValidationError as ModelError

from core.server import HUB_KEY, create_app
from games.slime_rancher2.adapter import SlimeRancher2Adapter
from games.slime_rancher2.guide import search

ADAPTER = SlimeRancher2Adapter()
MAX_AGE = 2.0
PROTOTYPE_STATE = "http://127.0.0.1:43127/v1/state"


def fresh(timestamp: str) -> bool:
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(timestamp)).total_seconds()
    except (TypeError, ValueError):
        return False
    return -MAX_AGE <= age <= MAX_AGE


def create_sr2_app(*, relay: bool = True) -> web.Application:
    app = create_app()
    hub = app[HUB_KEY]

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
        if len(body) > 32768:
            raise web.HTTPRequestEntityTooLarge(max_size=32768, actual_size=len(body))
        try:
            await ingest(await request.json())
        except (ValueError, ValidationError, ModelError) as exc:
            return web.json_response({"error": str(exc)}, status=422)
        return web.json_response({"ok": True})

    async def handle_state(_request: web.Request) -> web.Response:
        frame = hub.latest_frames.get(ADAPTER.game_id)
        active = frame if frame and fresh(frame.timestamp) else None
        return web.json_response({"live": active is not None, "frame": active.model_dump(mode="json") if active else None})

    async def handle_search(request: web.Request) -> web.Response:
        query = request.query.get("q", "").strip()
        intent = request.query.get("intent", "any")
        level = request.query.get("level", "direction")
        if len(query) > 120 or intent not in {"any", "resource", "recipe", "goal"} or level not in {
            "direction", "approach", "walkthrough"
        }:
            return web.json_response({"error": "Invalid query, intent or level"}, status=400)
        frame = hub.latest_frames.get(ADAPTER.game_id)
        extensions = frame.extensions if frame and fresh(frame.timestamp) else None
        slots = (extensions or {}).get("vacpack_slots")
        if not isinstance(slots, list) or not all(
            isinstance(slot, dict) and type(slot.get("count")) is int and slot["count"] >= 0
            and (slot.get("itemId") is None or isinstance(slot["itemId"], str))
            for slot in slots
        ):
            slots = None
        return web.json_response({"results": search(query, intent, level, slots, request.query.get("entry"))})

    async def handle_theme(_request: web.Request) -> web.Response:
        return web.FileResponse(Path(__file__).with_name("ui_theme.json"))

    if relay:
        app.cleanup_ctx.append(relay_prototype)
    app.add_routes([
        web.post("/v1/snapshot", handle_snapshot),
        web.get("/sr2/state", handle_state),
        web.get("/sr2/search", handle_search),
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
