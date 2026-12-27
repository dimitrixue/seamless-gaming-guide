"""Pudding-inspired Edge WebView2 desktop shell + managed PyQt6 HUD worker."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from urllib.request import ProxyHandler, Request, build_opener

from core.launcher import URL, gateway
from core.runtime_paths import ROOT, RUNTIME

ICON = ROOT / "assets" / "yinluren.ico"


def _no_proxy_opener():
    return build_opener(ProxyHandler({}))


def _post_json(url: str, payload: dict, timeout: float = 2.5) -> dict | None:
    try:
        req = Request(
            url,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        with _no_proxy_opener().open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _get_json(url: str, timeout: float = 2.5) -> dict | None:
    try:
        with _no_proxy_opener().open(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return True
    if sys.platform == "win32":
        from ctypes import wintypes

        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _run_hud_worker(args: argparse.Namespace) -> int:
    """Headless-console PyQt6 worker running the real transparent click-through HUD + tray."""
    from PyQt6.QtCore import QTimer
    from PyQt6.QtGui import QAction, QIcon
    from PyQt6.QtWidgets import QApplication

    from core.hud_overlay import HudAppController
    from core.llm_client import load_llm_config
    from core.voice import VoiceSettings

    if getattr(sys, "frozen", False):
        sys.path.append(str(ROOT))

    app = QApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(False)
    if ICON.is_file():
        app.setWindowIcon(QIcon(str(ICON)))

    controller = HudAppController(
        app,
        args.server,
        auto_switch=True,
        always_on=not args.no_always_on,
        voice_enabled=not args.no_voice,
        include_in_capture=args.include_in_capture,
    )

    def tour_ids():
        return sorted(
            controller._games_catalog,
            key=lambda g: (
                (controller._games_catalog[g].get("manifest") or {})
                .get("desktop", {})
                .get("order", 99),
                g,
            ),
        )

    ordered_ids = tour_ids()
    tour_timer = QTimer()
    tour_timer.setInterval(4000)

    def advance_tour() -> None:
        if not ordered_ids:
            return
        cur = controller._active_game_id
        nxt = (
            ordered_ids[(ordered_ids.index(cur) + 1) % len(ordered_ids)]
            if cur in ordered_ids
            else ordered_ids[0]
        )
        try:
            controller.select_game(nxt, preview=True)
        except Exception:
            pass
        push_state()

    tour_timer.timeout.connect(advance_tour)

    def compute_voice_state() -> str:
        if not controller.voice_enabled:
            return "off"
        stage = getattr(controller, "_voice_stage", None)
        if stage in ("opening", "listening", "thinking", "playing"):
            return stage
        if controller._voice_active:
            return "listening" if controller._release_timer.isActive() else "thinking"
        if controller._asr_future:
            if not controller._asr_future.done():
                return "loading"
            if controller._asr_future.exception():
                return "asr_unavailable"
        return (
            "local_fallback"
            if controller._voice_settings.voice_id == "local"
            or not load_llm_config().api_key
            else "ready"
        )

    def snapshot_state() -> dict:
        aliases_raw = controller._hud_options(controller._active_game_id).get("hotkey_aliases")
        aliases = dict(aliases_raw) if isinstance(aliases_raw, dict) else {}
        return {
            "active_game_id": controller._active_game_id,
            "always_on": bool(controller.always_on),
            "include_in_capture": bool(controller.hud.include_in_capture),
            "voice_enabled": bool(controller.voice_enabled),
            "voice_state": compute_voice_state(),
            "voice_stage": getattr(controller, "_voice_stage", None),
            "collectibles_visible": bool(controller.collectibles_hud.isVisible()),
            "tour_active": bool(tour_timer.isActive()),
            "bindings": controller._bindings.model_dump(mode="json"),
            "hotkey_status": dict(controller._reg_status),
            "hotkey_aliases": aliases,
            "last_voice_metrics": dict(controller.last_voice_metrics),
        }

    pushing = {"in_flight": False, "pending": False}

    def push_state() -> None:
        if pushing["in_flight"]:
            if not pushing["pending"]:
                pushing["pending"] = True
                QTimer.singleShot(100, retry_push)
            return
        payload = snapshot_state()
        pushing["in_flight"] = True

        def _send():
            try:
                _post_json(
                    f"{args.server.rstrip('/')}/api/v1/desktop/hud-state",
                    payload,
                    timeout=1.5,
                )
            finally:
                pushing["in_flight"] = False

        threading.Thread(target=_send, daemon=True).start()

    def retry_push():
        pushing["pending"] = False
        push_state()

    def on_command(cmd: dict) -> None:
        action = str(cmd.get("action") or "")
        if action == "select_game":
            tour_timer.stop()
            gid = str(cmd.get("game_id") or "")
            if gid in controller._games_catalog:
                controller.select_game(gid, preview=bool(cmd.get("preview", True)))
        elif action == "set_always_on":
            controller.set_always_on(bool(cmd.get("value", True)))
        elif action == "set_capture":
            controller.set_capture(bool(cmd.get("value", False)))
        elif action == "set_voice_enabled":
            controller.set_voice_enabled(bool(cmd.get("value", True)))
        elif action == "trigger_hotkey":
            key = str(cmd.get("key") or "")
            if key:
                controller._handle_hotkey_action(key)
        elif action == "toggle_tour":
            want = cmd.get("value")
            if want is None:
                want = not tour_timer.isActive()
            if want:
                tour_timer.start()
                advance_tour()
            else:
                tour_timer.stop()
        elif action == "open_hotkey_settings":
            controller._open_hotkey_settings()
        elif action == "reload_voice_settings":
            controller._clear_bundle()
            controller._voice_settings = VoiceSettings.load()
            controller._setup_tray()
        elif action == "reload_catalog":
            controller.reload_catalog(cmd.get("game_id"))
            ordered_ids[:] = tour_ids()
        elif action == "shutdown":
            tour_timer.stop()
            controller.shutdown()
            return
        push_state()

    controller.desktop_command_received.connect(on_command)

    def on_turn_state(_turn, kind, _value):
        if kind in ("opening", "playing", "done"):
            push_state()

    controller.turn_event.connect(on_turn_state)
    controller.always_on_changed.connect(lambda _v: push_state())

    # Stop auto-tour automatically when real live telemetry arrives.
    def on_live_telemetry(payload: dict) -> None:
        src = (payload.get("source") or {}).get("adapter")
        if src != "demo_replay" and tour_timer.isActive():
            tour_timer.stop()
        push_state()

    controller.telemetry_received.connect(on_live_telemetry)

    def add_tray_controls(menu):
        first = menu.actions()[0] if menu.actions() else None
        for label_text, fn in (
            (
                "切换常伴悬浮窗",
                lambda: (
                    controller.set_always_on(not controller.always_on),
                    push_state(),
                ),
            ),
            (
                "切换 OBS 录屏可见",
                lambda: (
                    controller.set_capture(not controller.hud.include_in_capture),
                    push_state(),
                ),
            ),
        ):
            act = QAction(label_text, menu)
            act.triggered.connect(fn)
            if first:
                menu.insertAction(first, act)
            else:
                menu.addAction(act)
        if first:
            menu.insertSeparator(first)

    # Voice preferences and hotkey changes rebuild the tray menu.
    controller.tray_menu_created.connect(add_tray_controls)
    if controller._tray and controller._tray.contextMenu():
        add_tray_controls(controller._tray.contextMenu())

    if ordered_ids and not controller._active_game_id:
        try:
            controller.select_game(ordered_ids[0], preview=True)
        except Exception:
            pass

    controller.start_background_ws()
    push_state()

    heartbeat = QTimer()
    heartbeat.setInterval(1500)

    def tick() -> None:
        if args.parent_pid and not _pid_alive(args.parent_pid):
            tour_timer.stop()
            controller.shutdown()
            return
        push_state()

    heartbeat.timeout.connect(tick)
    heartbeat.start()

    return app.exec()


def _spawn_hud_worker(args: argparse.Namespace) -> subprocess.Popen | None:
    if args.no_hud:
        return None
    if getattr(sys, "frozen", False):
        cmd = [
            sys.executable,
            "--hud-worker",
            "--server",
            URL,
            "--parent-pid",
            str(os.getpid()),
        ]
    else:
        py = sys.executable
        if py.lower().endswith("python.exe"):
            pyw = py[:-10] + "pythonw.exe"
            if os.path.isfile(pyw):
                py = pyw
        cmd = [
            py,
            "-m",
            "core.desktop_app",
            "--hud-worker",
            "--server",
            URL,
            "--parent-pid",
            str(os.getpid()),
        ]
    if args.no_always_on:
        cmd.append("--no-always-on")
    if args.no_voice:
        cmd.append("--no-voice")
    if args.include_in_capture:
        cmd.append("--include-in-capture")
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.Popen(cmd, cwd=str(ROOT), creationflags=creationflags)


def _apply_windows_icon(window_title: str) -> None:
    if sys.platform != "win32" or not ICON.is_file():
        return
    try:
        user32 = ctypes.windll.user32
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        LR_DEFAULTSIZE = 0x0040
        WM_SETICON = 0x0080
        hicon_big = user32.LoadImageW(
            None, str(ICON), IMAGE_ICON, 48, 48, LR_LOADFROMFILE
        )
        hicon_small = user32.LoadImageW(
            None, str(ICON), IMAGE_ICON, 16, 16, LR_LOADFROMFILE
        )
        if not hicon_big:
            hicon_big = user32.LoadImageW(
                None, str(ICON), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE
            )
        for _ in range(25):
            hwnd = user32.FindWindowW(None, window_title)
            if hwnd:
                if hicon_big:
                    user32.SendMessageW(hwnd, WM_SETICON, 1, hicon_big)
                if hicon_small or hicon_big:
                    user32.SendMessageW(hwnd, WM_SETICON, 0, hicon_small or hicon_big)
                break
            time.sleep(0.15)
    except Exception:
        pass


def _launch_edge_app_fallback(url: str) -> int:
    edge = (
        shutil.which("msedge")
        or r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    )
    if not os.path.isfile(edge):
        if sys.platform == "win32":
            ctypes.windll.user32.MessageBoxW(
                0, "未找到 Edge 或 WebView2，请安装 WebView2 运行时。", "引路人", 0x10
            )
        return 1
    # The regular Edge profile may hand off to an existing process and exit immediately.
    profile = RUNTIME / "edge-profile"
    proc = subprocess.Popen(
        [
            edge,
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--disable-background-mode",
            f"--app={url}",
            "--window-size=1220,780",
        ]
    )
    proc.wait()
    return 0


def _acquire_single_instance_lock() -> object | None:
    """Simple cross-run lock file on Windows to prevent duplicate app launches."""
    RUNTIME.mkdir(parents=True, exist_ok=True)
    lock_path = RUNTIME / "desktop_webview.lock"
    if sys.platform == "win32":
        import msvcrt

        fh = open(lock_path, "a+")
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return fh
        except OSError:
            fh.close()
            return None
    return open(lock_path, "a+")


def _release_lock(fh) -> None:
    if fh is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    try:
        fh.close()
    except OSError:
        pass


def _stop_hud_worker(proc) -> None:
    # The gateway must still be serving the command and stream during shutdown.
    if proc.poll() is not None:
        return
    _post_json(f"{URL}/api/v1/desktop/command", {"action": "shutdown"}, timeout=1.0)
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.wait(timeout=2.0)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="引路人 · 温暖陪伴桌面客户端")
    parser.add_argument("--hud-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--parent-pid", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--server", default=URL, help="Unified gateway URL")
    parser.add_argument(
        "--no-voice", action="store_true", help="Disable local voice assistant"
    )
    parser.add_argument(
        "--include-in-capture", action="store_true", help="Allow OBS capture of HUD"
    )
    parser.add_argument(
        "--no-always-on",
        action="store_true",
        help="Start HUD without always-on standby",
    )
    parser.add_argument(
        "--no-hud",
        action="store_true",
        help="Launch desktop UI without spawning HUD worker",
    )
    parser.add_argument(
        "--show-onboarding",
        action="store_true",
        help="Force show 3-step onboarding modal",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="Run automated startup verification and exit",
    )
    args = parser.parse_args(argv)

    if args.hud_worker:
        return _run_hud_worker(args)

    if getattr(sys, "frozen", False):
        sys.path.append(str(ROOT))

    lock = _acquire_single_instance_lock()
    if lock is None:
        if sys.platform == "win32":
            ctypes.windll.user32.MessageBoxW(
                0, "引路人已经在运行中，请从任务栏或系统托盘打开。", "引路人", 0x40
            )
        return 0

    app_url = f"{URL}/app" + ("?onboarding=1" if args.show_onboarding else "")
    hud_proc: subprocess.Popen | None = None

    try:
        with gateway(), ExitStack() as cleanup:
            hud_proc = _spawn_hud_worker(args)
            if hud_proc is not None:
                cleanup.callback(_stop_hud_worker, hud_proc)

            if args.smoke_test:
                deadline = time.monotonic() + 15.0
                hud_ok = args.no_hud
                bootstrap = None
                while time.monotonic() < deadline:
                    bootstrap = _get_json(
                        f"{URL}/api/v1/desktop/bootstrap", timeout=2.0
                    )
                    if bootstrap and (
                        hud_ok or (bootstrap.get("hud") or {}).get("hud_connected")
                    ):
                        hud_ok = True
                        break
                    time.sleep(0.25)
                (RUNTIME / "desktop-ready.json").write_text(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "ok": bool(hud_ok and bootstrap and bootstrap.get("games")),
                            "games": len((bootstrap or {}).get("games") or []),
                            "hud_connected": bool(
                                (bootstrap or {}).get("hud", {}).get("hud_connected")
                            ),
                            "has_mascot": bool((bootstrap or {}).get("has_mascot")),
                            "time": time.time(),
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                return 0 if hud_ok and bootstrap and bootstrap.get("games") else 1

            try:
                import webview

                window_title = "引路人 · 你的单机游戏随行伙伴"
                win = webview.create_window(
                    window_title,
                    app_url,
                    width=1220,
                    height=780,
                    min_size=(960, 620),
                    background_color="#FFFFFF",
                    text_select=True,
                )

                def _on_loaded():
                    threading.Thread(
                        target=_apply_windows_icon, args=(window_title,), daemon=True
                    ).start()

                win.events.loaded += _on_loaded
                webview.start(gui="edgechromium")
                return 0
            except Exception as exc:
                print(
                    f"[desktop] pywebview fallback ({exc}); opening Edge app mode",
                    flush=True,
                )
                return _launch_edge_app_fallback(app_url)
    finally:
        _release_lock(lock)


if __name__ == "__main__":
    raise SystemExit(main())
