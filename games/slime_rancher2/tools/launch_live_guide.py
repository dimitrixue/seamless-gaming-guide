"""One entry point for shared server, SR2 file adapter and the standard PyQt HUD."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
from core.hotkeys import load_hotkey_bindings

ROOT = Path(__file__).resolve().parents[3]
RUNTIME = ROOT / "data" / "runtime"
SERVER = "http://127.0.0.1:17890"


LOG_LIMIT = 5 * 1024 * 1024


def log_path(component: str) -> Path:
    return RUNTIME / f"sr2-unified-{component}.log"


def open_log(component: str):
    path = log_path(component)
    if path.exists() and path.stat().st_size >= LOG_LIMIT:
        path.replace(path.with_suffix(".log.1"))
    return path.open("a", encoding="utf-8")


def server_status() -> dict:
    try:
        with build_opener(ProxyHandler({})).open(SERVER + "/health", timeout=1) as response:
            data = json.load(response)
        if isinstance(data, dict) and data.get("status") == "ok" and isinstance(data.get("connected_games"), dict):
            return data
    except (OSError, ValueError, URLError):
        pass
    return {}


def health() -> bool:
    return bool(server_status())


def launch(args) -> int:
    from games.slime_rancher2.bridge import fresh, read_snapshot, snapshot_path

    RUNTIME.mkdir(parents=True, exist_ok=True)
    if args.check:
        path = args.snapshot or snapshot_path()
        status = server_status()
        healthy = bool(status)
        connection = status.get("connected_games", {}).get("slime_rancher2", {})
        try:
            snapshot = read_snapshot(path)
        except (ValueError, OSError):
            snapshot = {}
        from importlib.util import find_spec
        print(json.dumps({"voice_supported": "voice" in status.get("features", []),
                          "voice_dependencies": all(find_spec(name) for name in ("pyaudio", "sherpa_onnx", "numpy")),
                          "asr_model_ready": all((RUNTIME / "voice" / name).is_file() for name in
                                                 ("encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx", "tokens.txt")),
                          "voice_key": load_hotkey_bindings().voice_assistant,
                          "guide_key": load_hotkey_bindings().progressive_guide, "server": SERVER, "healthy": healthy, "snapshot_exists": path.is_file(),
                          "connected": bool(connection.get("connected")), "hz": connection.get("hz"),
                          "subscriber_count": status.get("subscriber_count"),
                          "logs": {name: str(log_path(name)) for name in ("server", "adapter", "hud")},
                          "snapshot_fresh": fresh(snapshot.get("capturedAtUtc")),
                          "mod_version": snapshot.get("modVersion"),
                          "snapshot_path": str(path), "hud": "core.hud_overlay"}, ensure_ascii=False))
        return 0 if healthy else 1
    # Prevent repeated desktop clicks from creating competing adapter/launcher processes.
    lock = (RUNTIME / "sr2-unified-launcher.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            if not lock.read(1):
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                print(f"引路人已运行：{load_hotkey_bindings().progressive_guide} 分层指引，F1 按住说话。", flush=True)
                return 0
        logs = []
        children = []

        def spawn(module: str, options: list[str], name: str):
            handle = open_log(name)
            logs.append(handle)
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            process = subprocess.Popen([sys.executable, "-u", "-m", module, *options], cwd=ROOT, env=env,
                                       stdout=handle, stderr=subprocess.STDOUT,
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            children.append(process)
            return process

        def interrupted(_signum, _frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, interrupted)
        try:
            status = server_status()
            if status and "voice" not in status.get("features", []):
                raise RuntimeError("当前统一服务版本不支持语音，请关闭旧服务后重新启动助手。")
            if not status:
                server = spawn("core.server", ["--host", "127.0.0.1", "--port", "17890"], "server")
                deadline = time.monotonic() + 15
                while not health():
                    if server.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError("统一服务启动失败，查看 data/runtime/sr2-unified-server.log")
                    time.sleep(0.2)
                # Shared service may be used by other games. Leave it running
                # when this game's HUD closes; do not terminate a shared daemon.
                children.remove(server)
            bridge_options = ["--server", SERVER]
            if args.snapshot:
                bridge_options.extend(["--snapshot", str(args.snapshot)])
            bridge = spawn("games.slime_rancher2.bridge", bridge_options, "adapter")
            hud = None if args.no_hud else spawn("core.hud_overlay", ["--server", SERVER, "--game", "slime_rancher2"], "hud")
            print(f"{load_hotkey_bindings().progressive_guide} 分层指引 | F1 按住说话 | F2 收起提示 | F3 开关常显 | Alt+H 收集导航", flush=True)
            if args.cli:
                return subprocess.call([sys.executable, "-m", "core.guide_cli", "--server", SERVER,
                                        "--game", "slime_rancher2", "--push-to-hud"], cwd=ROOT)
            while bridge.poll() is None and (hud is None or hud.poll() is None):
                time.sleep(0.5)
            return (hud.returncode if hud and hud.returncode is not None else bridge.returncode) or 0
        except KeyboardInterrupt:
            return 0
        finally:
            for child in reversed(children):
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=4)
            for handle in logs:
                handle.close()
    finally:
        lock.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--cli", action="store_true", help="Also open the shared interactive CLI in this console")
    parser.add_argument("--no-hud", action="store_true", help="Run the shared service and adapter only")
    parser.add_argument("--check", action="store_true", help="Read-only diagnostics")
    return launch(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
