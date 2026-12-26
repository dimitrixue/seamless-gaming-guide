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


def _record(event: str) -> None:
    try:
        with (RUNTIME / "gta5-launcher.log").open("a", encoding="utf-8") as log:
            print(time.strftime("%Y-%m-%d %H:%M:%S"), f"launcher={os.getpid()}", event, file=log)
    except OSError:
        pass


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    _record(f"stopping pid={process.pid}")
    process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _start(stack: ExitStack, module: str, log_name: str, *args: str) -> subprocess.Popen:
    log = stack.enter_context((RUNTIME / log_name).open("a", encoding="utf-8"))
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONFAULTHANDLER": "1", "PYTHONIOENCODING": "utf-8"}
    process = subprocess.Popen(
        [sys.executable, "-u", "-m", module, *args], cwd=ROOT,
        stdout=log, stderr=subprocess.STDOUT, env=env,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
    )
    stack.callback(_stop, process)
    _record(f"started {module} pid={process.pid}")
    return process


def _run_guide(stack: ExitStack, cli: list[str], hud_args: list[str] | None) -> int:
    def start_hud() -> subprocess.Popen:
        return _start(stack, "core.hud_overlay", "gta5-hud.log", *(hud_args or []))

    hud = start_hud() if hud_args else None
    terminal = subprocess.Popen(cli, cwd=ROOT)
    stack.callback(_stop, terminal)
    _record(f"started cli pid={terminal.pid}")
    retries = 0
    while hud is not None and terminal.poll() is None:
        code = hud.poll()
        if code is None:
            time.sleep(0.5)
            continue
        _record(f"hud exit pid={hud.pid} code={code}")
        # Tray quit and duplicate instances exit cleanly. Never reopen those.
        if code == 0 or retries >= 2:
            break
        retries += 1
        _record(f"restarting hud attempt={retries}")
        hud = start_hud()
    result = terminal.wait()
    _record(f"cli exit pid={terminal.pid} code={result}")
    return result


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
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="启动 GTA V 故事模式的统一服务、HUD 和终端攻略")
    parser.add_argument("--file-bridge", action="store_true", help="启动旧版 Mod 的文件遥测桥接")
    parser.add_argument("--source", type=Path, help="覆盖文件桥接的遥测位置")
    parser.add_argument("--no-hud", action="store_true")
    parser.add_argument("--no-auto-analysis", action="store_true", help="关闭后台自动识图和行情识别")
    parser.add_argument("--include-in-capture", action="store_true", help="仅用于 OBS 录屏演示：允许系统截图与录屏捕获浮窗（默认关闭防 VLM 自拍）")
    parser.add_argument("--exclude-from-capture", action="store_true", help="隐私/防自拍模式：从系统截图与录屏中隐藏浮窗（默认已开启）")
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
            hud_args = None
            if not args.no_hud and args.once is None:
                hud_args = ["--server", SERVER, "--game", "gta5", "--guide-screen-mode", args.screen_mode]
                if not args.no_auto_analysis and args.screen_mode != "never":
                    hud_args.append("--auto-analysis")
                    print("[gta5] 自动识图开启，前台游戏画面会发送到配置的视觉模型。托盘可暂停。", flush=True)
                if args.include_in_capture and not args.exclude_from_capture:
                    hud_args.append("--include-in-capture")
                if not args.auto_hide:
                    hud_args.append("--pinned")

            cli = [sys.executable, "-m", "core.guide_cli", "--game", "gta5", "--server", SERVER,
                   "--screen-mode", args.screen_mode, "--push-to-hud"]
            if args.once is not None:
                cli.extend(["--once", args.once])
            return _run_guide(stack, cli, hud_args)
    except KeyboardInterrupt:
        _record("keyboard interrupt")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
