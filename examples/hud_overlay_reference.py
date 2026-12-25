"""Runnable reference demo & headless verification for the Seamless Gaming Guide HUD.

This example demonstrates the complete HUD overlay & interactive guide lifecycle
without requiring any installed game:
1. Starts an in-process unified server (`core.server.create_app`) with a simulated
   LLM/VLM client and simulated player telemetry stream (rotating camera yaw +
   live collectibles/supplies/enemy entities).
2. Runs the real `HudAppController` (transparent click-through `HudOverlayWindow`,
   `CollectiblesOverlayWindow`, `QuickAskPopup`, `Win32HotkeyManager`, and tray).
3. Showcases:
   - 0ms local L1 preview followed by single-call background L1/L2/L3 LLM bundle
   - Silent anti-jump caching when L1 is already visible
   - Live compass & inline `{{loc:anchor_id}}` re-rendering on WS telemetry frames
   - Left collectibles panel (`Alt+H`) & missables deduplication on main HUD
   - Multi-game theme switching (`ui_theme.json`) and QuickAsk focus restoration

Usage:
    python -m examples.hud_overlay_reference --game re4_remake
    python -m examples.hud_overlay_reference --game gta5
    python -m examples.hud_overlay_reference --self-test
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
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

import aiohttp
from aiohttp import web

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.adapter_base import discover_manifests
from core.guide_agent import LlmGuideAgent
from core.hotkeys import load_hotkey_bindings
from core.hud_overlay import HudAppController
from core.knowledge import FileKnowledgeEngine
from core.llm_client import LlmResponse
from core.models import validate_telemetry_dict
from core.screen_capture import CapturedFrame, ScreenCaptureService
from core.server import create_app
from core.state_hub import StateHub


class DemoLlmClient:
    """Simulated OpenAI-compatible client with realistic async latency."""

    def __init__(self, delay_sec: float = 0.45) -> None:
        self.delay_sec = delay_sec
        self.calls: list[list[dict[str, Any]]] = []

    @property
    def is_configured(self) -> bool:
        return True

    async def chat(self, messages: list[dict[str, Any]], **_kwargs: Any) -> LlmResponse:
        self.calls.append(messages)
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)

        user_blob = str(messages[-1].get("content") or "")
        is_bundle = "ALL THREE progressive hint tiers" in str(messages[0].get("content") or "")
        if is_bundle:
            payload: dict[str, Any] = {
                "direction_deg": -45.0,
                "missables": ["离开本区前留意高处风车木架上的蓝色徽章"],
                "direction": {
                    "title": "风车谷仓方向 (AI 精修)",
                    "body": "向农场北侧带风车叶片的双层谷仓推进，先探查外围风车塔方向。",
                },
                "approach": {
                    "title": "风车机关思路",
                    "body": "目标木质齿轮位于 {{loc:live:demo_windmill_gear}} 附近，绕到谷仓背面爬梯上二楼即可进入风车塔。",
                },
                "walkthrough": {
                    "title": "风车齿轮分步解法",
                    "body": (
                        "1. 沿谷仓外侧绕至背面，走木梯上二楼平台 {{loc:live:demo_windmill_gear}}。\n"
                        "2. 穿门进入风车塔拾取木质齿轮，再回到一楼铁门机关处嵌入。"
                    ),
                    "source_ref": "Seamless Guide Reference Demo",
                },
            }
        else:
            payload = {
                "title": "AI 实时分析回应",
                "body": "已结合遥测坐标与画面完成分析：正前方谷仓二楼外墙设有可攀爬木梯。",
                "direction_deg": -28.0,
                "need_screen": False,
                "missables": ["留意谷仓屋檐下的贵重品挂灯"],
                "follow_up_prompt": f"问题已收到（上下文长度 {len(user_blob)} 字符）",
            }

        return LlmResponse(
            content=json.dumps(payload, ensure_ascii=False),
            model="demo-flash",
            latency_ms=int(round(self.delay_sec * 1000)),
            prompt_tokens=320,
            completion_tokens=110,
            reasoning_tokens=0,
            total_tokens=430,
        )


class DemoScreenCapture(ScreenCaptureService):
    """Non-intrusive fake screen capture for environments without a live game."""

    def capture(self, game_id: str, **kwargs: Any) -> CapturedFrame:
        return CapturedFrame(
            ok=True,
            source="game_window",
            width=1280,
            height=720,
            mime_type="image/jpeg",
            image_base64="ZmFrZV9kZW1vX2pwZWc=",
            saved_path=str(self.captures_dir / f"{game_id}_demo.jpg"),
            window_title=f"{game_id} (Demo)",
        )


def build_demo_telemetry_frame(game_id: str, step: int, *, include_elite: bool = False) -> dict[str, Any]:
    """Build a valid TelemetryFrame v1.0 dict with rotating yaw and live entities."""
    manifests = discover_manifests()
    manifest = (manifests.get(game_id) or {}).get("manifest") or {}
    coord_sys = manifest.get("coord_system") or {
        "up_axis": "y",
        "handedness": "right",
        "unit": "meter",
        "yaw_zero": "north_+z",
    }

    yaw_deg = ((step * 18) % 360) - 180.0
    offset_x = math.sin(step * 0.25) * 2.5
    offset_z = math.cos(step * 0.25) * 2.5

    # For re4_remake, coordinates sit in Chapter 1 Farm (zone_id 43300, objective 1103)
    # so FileKnowledgeEngine produces an instant 0ms local L1 preview from real knowledge!
    if game_id == "re4_remake":
        base_pos = {"x": 51.9 + offset_x, "y": 3.26, "z": -79.38 + offset_z}
        zone_id = "43300"
        zone_name = "农场"
        obj_id: int | str = 1103
        obj_text = "前往湖畔"
        gear_pos = {"x": 58.0, "y": 6.4, "z": -71.0}
        medallion_pos = {"x": 45.0, "y": 4.8, "z": -85.0}
        herb_pos = {"x": 54.5, "y": 3.26, "z": -76.5}
    else:
        base_pos = {"x": 10.0 + offset_x, "y": 2.0 + offset_z, "z": 1.5}
        zone_id = "demo_zone_01"
        zone_name = "示例引导测试区"
        obj_id = "demo_obj_01"
        obj_text = "演示主线引导与动态方位"
        gear_pos = {"x": 18.0, "y": 12.0, "z": 3.5}
        medallion_pos = {"x": 4.0, "y": -6.0, "z": 2.2}
        herb_pos = {"x": 13.0, "y": 5.0, "z": 1.5}

    enemies: list[dict[str, Any]] = []
    if include_elite:
        enemies.append(
            {
                "id": "demo_elite_01",
                "name": "示例精英敌对单位",
                "kind": "ch01_salvador" if game_id == "re4_remake" else "demo_elite",
                "position": {"x": base_pos["x"] + 6.0, "y": base_pos["y"], "z": base_pos["z"] + 4.0},
                "distance": 7.2,
                "health": 4200,
                "max_health": 5000,
                "status": "combat",
            }
        )

    frame_dict: dict[str, Any] = {
        "schema_version": "1.0",
        "game_id": game_id,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": {
            "adapter": "hud_overlay_reference_demo",
            "transport": "http_push",
            "engine": str(manifest.get("engine") or "ReferenceEngine"),
        },
        "capabilities": {
            "position": True,
            "heading": True,
            "camera": True,
            "vitals": True,
            "objective": True,
            "region": True,
            "economy": True,
            "entities": True,
            "screen_capture": True,
        },
        "session": {
            "mode": "main",
            "in_combat": include_elite,
            "in_cutscene": False,
        },
        "region": {
            "chapter": 1,
            "zone_id": zone_id,
            "zone_name": zone_name,
        },
        "objective": {
            "current_id": obj_id,
            "current_text": obj_text,
        },
        "pose": {
            "position": base_pos,
            "heading_yaw_deg": yaw_deg,
            "camera": {
                "position": base_pos,
                "yaw_deg": yaw_deg,
                "pitch_deg": -5.0,
            },
            "coord_system": coord_sys,
        },
        "vitals": {
            "health": 980,
            "max_health": 1260,
            "health_ratio": round(980 / 1260, 4),
        },
        "entities": {
            "nearby_hostiles": enemies,
            "nearby_interactables": [
                {
                    "id": "demo_windmill_gear",
                    "name": "木质齿轮 / 机关目标",
                    "kind": "key_item",
                    "zone_id": zone_id,
                    "position": gear_pos,
                    "distance": 10.2,
                },
                {
                    "id": "demo_collectible_medallion",
                    "name": "风车高处蓝色徽章",
                    "kind": "blue_medallion",
                    "zone_id": zone_id,
                    "position": medallion_pos,
                    "distance": 9.1,
                },
                {
                    "id": "demo_supply_herb",
                    "name": "绿色草药补给",
                    "kind": "healing",
                    "zone_id": zone_id,
                    "position": herb_pos,
                    "distance": 3.8,
                },
            ],
        },
    }
    if game_id != "re4_remake":
        frame_dict["extensions"] = {
            "local_advisory": {
                "title": "示例目标方向",
                "direction": "沿当前演示目标的标记前进。",
                "approach": "靠近带标记的机关并观察提示。",
                "walkthrough": "在机关提示出现后操作，等待目标更新。",
            },
        }
        briefing_key = (manifest.get("hud") or {}).get("briefing_extension")
        if briefing_key:
            frame_dict["extensions"][briefing_key] = "示例金牌条件：在计时内完成当前目标。"
    return validate_telemetry_dict(frame_dict).model_dump(mode="json")


def _pick_free_port(preferred: int | None = 17895) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if preferred and preferred > 0:
            try:
                sock.bind(("127.0.0.1", preferred))
                return int(sock.getsockname()[1])
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _EmbeddedDemoServer:
    """Runs `core.server.create_app` + simulated telemetry in a background thread."""

    def __init__(self, game_id: str, port: int, llm_delay_sec: float = 0.45) -> None:
        self.game_id = game_id
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self.llm = DemoLlmClient(delay_sec=llm_delay_sec)
        self.hub = StateHub()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._step = 0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            raise RuntimeError("Embedded demo server failed to start in time")

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def _run(self) -> None:
        asyncio.run(self._async_main())

    async def _async_main(self) -> None:
        knowledge = FileKnowledgeEngine()
        capture = DemoScreenCapture()
        agent = LlmGuideAgent(knowledge_engine=knowledge, llm_client=self.llm, screen_capture=capture)
        app = create_app(hub=self.hub, guide_agent=agent, screen_capture=capture)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", self.port)
        await site.start()
        try:
            async with aiohttp.ClientSession() as session:
                # Push initial telemetry frame before signaling ready
                await session.post(
                    f"{self.base_url}/api/v1/telemetry",
                    json=build_demo_telemetry_frame(self.game_id, 0),
                )
                self._ready.set()
                while not self._stop.is_set():
                    await asyncio.sleep(0.5)
                    self._step += 1
                    frame = build_demo_telemetry_frame(self.game_id, self._step)
                    try:
                        await session.post(f"{self.base_url}/api/v1/telemetry", json=frame)
                    except Exception:
                        pass
        finally:
            await runner.cleanup()


def run_self_test(game_id: str = "re4_remake") -> int:
    """Headless end-to-end verification of HUD features against an embedded server."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    port = _pick_free_port(0)
    catalog = discover_manifests()
    server = _EmbeddedDemoServer(game_id=game_id, port=port, llm_delay_sec=0.35)
    server.start()

    with tempfile.TemporaryDirectory() as tmpdir:
        hotkeys_path = Path(tmpdir) / "hotkeys.json"
        controller = HudAppController(
            app=app,
            server_url=server.base_url,
            initial_game_id=game_id,
            hotkeys_path=hotkeys_path,
        )
        controller.start_background_ws()
        try:
            # 1. Wait until WS telemetry populates _latest_frame
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and controller._latest_frame is None:
                app.processEvents()
                time.sleep(0.05)
            assert controller._latest_frame is not None, "Expected telemetry frame via WS /ws/stream"
            assert controller._latest_frame.game_id == game_id
            assert controller.hud._theme.theme_id == catalog[game_id]["ui_theme"]["theme_id"]

            # 2. Trigger Alt+G: 0ms local L1 preview must render immediately
            controller._handle_hotkey_action("progressive_guide")
            app.processEvents()
            assert controller.hud.isVisible(), "HUD should become visible immediately on L1 preview"
            initial_l1_title = controller.hud._title_label.text()
            initial_l1_body = controller.hud._body_label.text()
            assert initial_l1_title, "0ms L1 preview must provide a non-empty title"

            local_locked = bool(controller._cached_bundle and controller._cached_bundle.get("lock_local"))
            if local_locked:
                assert not controller._request_in_flight, (
                    "Local advisory bundle should lock at 0ms without background AI call"
                )
                assert len(server.llm.calls) == 0, "Locked local bundle must not call background LLM"
                controller._handle_hotkey_action("progressive_guide")
                app.processEvents()
                assert controller._cached_tier_idx == 1
                assert "靠近带标记的机关" in controller.hud._body_label.text()
                controller._handle_hotkey_action("progressive_guide")
                app.processEvents()
                assert controller._cached_tier_idx == 2
                assert "等待目标更新" in controller.hud._body_label.text()
            else:
                assert controller._request_in_flight, "Background progressive bundle should be in flight"

                # 3. Wait for background LLM bundle to complete; visible L1 title/body must NOT jump
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline and controller._request_in_flight:
                    app.processEvents()
                    time.sleep(0.05)
                assert not controller._request_in_flight
                assert controller._cached_bundle is not None, "LLM progressive bundle should be cached"
                assert controller.hud._title_label.text() == initial_l1_title, (
                    "Visible L1 title must not be overwritten mid-read when LLM bundle completes"
                )
                assert initial_l1_body.split("<br/><span")[0] in controller.hud._body_label.text()

                # 4. Second Alt+G must switch to L2 from cached bundle (with {{loc:...}} template)
                controller._handle_hotkey_action("progressive_guide")
                app.processEvents()
                assert controller._cached_tier_idx == 1
                assert "风车机关思路" in controller.hud._title_label.text()
                assert controller.hud._active_body_template and "{{loc:" in controller.hud._active_body_template

                # 5. Live telemetry yaw change must dynamically update {{loc:...}} rendered body
                body_before_turn = controller.hud._body_label.text()
                turned_frame = build_demo_telemetry_frame(game_id, step=15)
                controller._on_telemetry(turned_frame)
                app.processEvents()
                assert controller.hud._body_label.text() != body_before_turn, (
                    "Inline {{loc:...}} tag should re-render dynamically when player rotates"
                )

            # 6. Alt+H / Num 2 toggles left briefing/collectibles panel and suppresses duplicate collectibles on main HUD
            hud_opts = catalog[game_id]["manifest"].get("hud") or {}
            if hud_opts.get("auto_show_briefing_panel"):
                assert controller.collectibles_hud.isVisible()
                controller._handle_hotkey_action("toggle_collectibles")
                app.processEvents()
                assert not controller.collectibles_hud.isVisible()
            controller._handle_hotkey_action("toggle_collectibles")
            app.processEvents()
            assert controller.collectibles_hud.isVisible()
            if game_id == "re4_remake":
                assert "蓝色徽章" in controller.collectibles_hud._list_label.text()
            if hud_opts.get("briefing_extension"):
                assert "示例金牌条件" in controller.collectibles_hud._list_label.text()
            assert "未收集点位:" not in controller.hud._missables_label.text()

            # 7. Switch themes across all discovered games
            for gid in sorted(catalog):
                controller._preview_theme(gid)
                app.processEvents()
                assert controller.hud._current_game_id == gid

            print(
                f"HUD reference example self-test passed (game={game_id}, server={server.base_url}, "
                f"llm_calls={len(server.llm.calls)})."
            )
            return 0
        finally:
            controller.shutdown()
            server.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description="Interactive HUD overlay & guide feature reference demo")
    parser.add_argument("--game", default="re4_remake", choices=sorted(discover_manifests()), help="Initial game theme")
    parser.add_argument("--port", type=int, default=17895, help="Local port for embedded demo server")
    parser.add_argument("--self-test", action="store_true", help="Run headless verification and exit")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test(args.game)

    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication

    port = _pick_free_port(args.port)
    server = _EmbeddedDemoServer(game_id=args.game, port=port, llm_delay_sec=0.45)
    server.start()

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    controller = HudAppController(app=app, server_url=server.base_url, initial_game_id=args.game)
    controller.start_background_ws()

    bindings = load_hotkey_bindings()
    print("\n" + "=" * 68, flush=True)
    print(f"引路人 · 悬浮窗参考示例已启动 (game={args.game}, server={server.base_url})", flush=True)
    print(
        f"- 全局热键: {bindings.progressive_guide}=0ms L1→L2→L3 | "
        f"{bindings.toggle_collectibles}=左侧全收集 | {bindings.screen_analyze}=VLM看图 | "
        f"{bindings.quick_ask}=提问纠偏 | {bindings.toggle_hud}=显隐HUD",
        flush=True,
    )
    print("- 也可右键系统托盘图标 -> 切换游戏主题 / 自定义热键 / 退出 HUD", flush=True)
    print("=" * 68, flush=True)

    # Show an initial hint after WS settles so users immediately see the HUD on launch
    QTimer.singleShot(800, lambda: controller._handle_hotkey_action("progressive_guide"))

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
