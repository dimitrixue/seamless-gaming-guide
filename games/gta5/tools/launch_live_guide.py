from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[3]
RUNTIME = ROOT / "data" / "runtime"
SERVER = "http://127.0.0.1:17890"


def _health() -> dict | None:
    try:
        with urlopen(f"{SERVER}/health", timeout=0.5) as response:
            payload = json.load(response)
            return payload if isinstance(payload, dict) and "connected_games" in payload else None
    except (OSError, ValueError):
        return None


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _start(stack: ExitStack, module: str, log_name: str, *args: str) -> subprocess.Popen:
    log = stack.enter_context((RUNTIME / log_name).open("a", encoding="utf-8"))
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    process = subprocess.Popen(
        [sys.executable, "-u", "-m", module, *args], cwd=ROOT,
        stdout=log, stderr=subprocess.STDOUT, env=env,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
    )
    stack.callback(_stop, process)
    return process


def _has_fresh_legacy_telemetry(max_age_sec: float = 30.0) -> bool:
    candidates = [Path(tempfile.gettempdir()) / "gtav_ai_telemetry.json"]
    if os.name == "nt":
        candidates.append(Path.home() / "AppData" / "Local" / "Temp" / "gtav_ai_telemetry.json")
    now = time.time()
    for path in candidates:
        try:
            if path.is_file() and (now - path.stat().st_mtime) <= max_age_sec:
                return True
        except OSError:
            continue
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="启动 GTA V 故事模式的统一服务、HUD 和终端攻略")
    parser.add_argument("--file-bridge", action="store_true", help="启动旧版 Mod 的文件遥测桥接")
    parser.add_argument("--source", type=Path, help="覆盖文件桥接的遥测位置")
    parser.add_argument("--no-hud", action="store_true")
    parser.add_argument("--auto-hide", action="store_true", help="HUD 提示超时后自动隐藏（默认常驻显示）")
    parser.add_argument("--once", metavar="QUESTION")
    parser.add_argument("--screen-mode", choices=("auto", "always", "never"), default="auto")
    parser.add_argument("--diagnose", action="store_true", help="检查窗口和统一遥测，随后退出")
    parser.add_argument("--game-dir", type=Path, help="诊断时检查指定游戏目录的加载器")
    args = parser.parse_args()

    if args.diagnose:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from core.screen_capture import diagnose_game_environment

        status = diagnose_game_environment("gta5", game_dir=args.game_dir, hub_health=_health())
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0

    RUNTIME.mkdir(parents=True, exist_ok=True)
    try:
        with ExitStack() as stack:
            if _health() is None:
                server = _start(stack, "core.server", "gta5-server.log", "--host", "127.0.0.1", "--port", "17890")
                deadline = time.monotonic() + 10
                while _health() is None:
                    if server.poll() is not None or time.monotonic() >= deadline:
                        print(f"统一服务启动失败，详见 {RUNTIME / 'gta5-server.log'}", file=sys.stderr)
                        return 1
                    time.sleep(0.15)

            use_bridge = args.file_bridge or args.source is not None
            if not use_bridge and _has_fresh_legacy_telemetry():
                print("[gta5] 检测到旧版文件遥测正在更新，已自动启用文件遥测桥接。", flush=True)
                use_bridge = True
            if use_bridge:
                source = ["--source", str(args.source.resolve())] if args.source else []
                _start(stack, "games.gta5.adapter", "gta5-bridge.log", "--server", SERVER, *source)
            if not args.no_hud and args.once is None:
                hud_args = ["--server", SERVER, "--game", "gta5"]
                if not args.auto_hide:
                    hud_args.append("--pinned")
                _start(stack, "core.hud_overlay", "gta5-hud.log", *hud_args)

            cli = [sys.executable, "-m", "core.guide_cli", "--game", "gta5", "--server", SERVER,
                   "--screen-mode", args.screen_mode, "--push-to-hud"]
            if args.once is not None:
                cli.extend(["--once", args.once])
            return subprocess.run(cli, cwd=ROOT).returncode
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
