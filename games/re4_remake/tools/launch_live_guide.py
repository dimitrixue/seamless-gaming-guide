from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import IO
from urllib.error import URLError
from urllib.request import urlopen

from core.hotkeys import load_hotkey_bindings


REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_TELEMETRY_SOURCE = Path(r"E:\RE\RE4\reframework\data\telemetry_state.json")
RUNTIME_DIR = REPO_ROOT / "data" / "runtime"
SERVER_LOG_PATH = RUNTIME_DIR / "server.log"
ADAPTER_LOG_PATH = RUNTIME_DIR / "re4_adapter.log"
HUD_LOG_PATH = RUNTIME_DIR / "hud.log"


def _health_ok(server_url: str, timeout: float = 1.0) -> bool:
    try:
        with urlopen(f"{server_url}/health", timeout=timeout) as resp:
            return resp.status == 200
    except (URLError, OSError, TimeoutError):
        return False


def _tail_lines(path: Path, max_lines: int = 20) -> str:
    if not path.is_file():
        return "(log file not created)"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:]) if lines else "(log file is empty)"
    except OSError as exc:
        return f"(unable to read log: {exc})"


def _stop_process(proc: subprocess.Popen[bytes] | None, name: str) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2.0)
    except OSError as exc:
        print(f"[launcher] Warning stopping {name}: {exc}", file=sys.stderr)


def _describe_telemetry_source(source: Path) -> str:
    if not source.is_file():
        return f"未检测到文件 ({source}) —— 可先开游戏或直接使用 /img / /screen / /correct"
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
        err = raw.get("error")
        stage = raw.get("stage_id")
        obj = (raw.get("objective") or {}).get("purpose_text")
        if raw.get("position"):
            return f"已就绪 (stage={stage}, obj={obj or '无'})"
        return f"文件存在但暂未进入可操控角色 ({err or 'waiting_for_player'})"
    except Exception as exc:
        return f"文件存在但读取中 ({exc})"


def main() -> int:
    parser = argparse.ArgumentParser(description="One-click launcher for RE4 live guide stack")
    parser.add_argument("--host", default="127.0.0.1", help="Unified server bind host")
    parser.add_argument("--port", type=int, default=17890, help="Unified server port")
    parser.add_argument("--source", type=Path, default=DEFAULT_TELEMETRY_SOURCE, help="RE4 telemetry_state.json path")
    parser.add_argument("--interval", type=float, default=0.25, help="Adapter polling interval (sec)")
    parser.add_argument(
        "--hint-level",
        choices=("direction", "approach", "walkthrough"),
        default="direction",
        help="Initial progressive hint tier",
    )
    parser.add_argument(
        "--screen-mode",
        choices=("auto", "always", "never"),
        default="auto",
        help="On-demand VLM capture policy",
    )
    parser.add_argument("--no-hud", action="store_true", help="Disable transparent HUD overlay and global hotkeys")
    parser.add_argument("--once", default=None, help="Optional single question (non-interactive)")
    args = parser.parse_args()

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    connect_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    server_url = f"http://{connect_host}:{args.port}"

    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    server_proc: subprocess.Popen[bytes] | None = None
    adapter_proc: subprocess.Popen[bytes] | None = None
    hud_proc: subprocess.Popen[bytes] | None = None
    log_handles: list[IO[str]] = []
    reused_server = False

    def _handle_signal(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
    prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)

    try:
        if _health_ok(server_url):
            reused_server = True
            print(f"[launcher] 检测到运行中的统一服务，直接复用: {server_url}")
        else:
            server_log = SERVER_LOG_PATH.open("a", encoding="utf-8")
            log_handles.append(server_log)
            server_cmd = [
                sys.executable,
                "-u",
                "-m",
                "core.server",
                "--host",
                args.host,
                "--port",
                str(args.port),
            ]
            server_proc = subprocess.Popen(
                server_cmd,
                cwd=str(REPO_ROOT),
                stdout=server_log,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )

            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if server_proc.poll() is not None:
                    print(f"[launcher] 统一服务提前退出 (code={server_proc.returncode})。", file=sys.stderr)
                    print(_tail_lines(SERVER_LOG_PATH), file=sys.stderr)
                    return 1
                if _health_ok(server_url, timeout=0.5):
                    break
                time.sleep(0.15)
            else:
                print(f"[launcher] 等待统一服务就绪超时: {server_url}/health", file=sys.stderr)
                print(_tail_lines(SERVER_LOG_PATH), file=sys.stderr)
                return 1

        adapter_log = ADAPTER_LOG_PATH.open("a", encoding="utf-8")
        log_handles.append(adapter_log)
        adapter_cmd = [
            sys.executable,
            "-u",
            "-m",
            "games.re4_remake.adapter",
            "--source",
            str(args.source),
            "--server",
            server_url,
            "--interval",
            str(args.interval),
        ]
        adapter_proc = subprocess.Popen(
            adapter_cmd,
            cwd=str(REPO_ROOT),
            stdout=adapter_log,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )

        # Allow bridge a brief moment to push initial frame if telemetry is already active
        time.sleep(0.4)
        if adapter_proc.poll() is not None:
            print(f"[launcher] RE4 遥测桥接器异常退出 (code={adapter_proc.returncode})。", file=sys.stderr)
            print(_tail_lines(ADAPTER_LOG_PATH), file=sys.stderr)
            return 1

        hud_status = "未启用 (--no-hud / --once)"
        if not args.no_hud and not args.once:
            start_log_size = HUD_LOG_PATH.stat().st_size if HUD_LOG_PATH.is_file() else 0
            hud_log = HUD_LOG_PATH.open("a", encoding="utf-8")
            log_handles.append(hud_log)
            hud_cmd = [
                sys.executable,
                "-u",
                "-m",
                "core.hud_overlay",
                "--server",
                server_url,
                "--game",
                "re4_remake",
            ]
            hud_proc = subprocess.Popen(
                hud_cmd,
                cwd=str(REPO_ROOT),
                stdout=hud_log,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
            hud_deadline = time.monotonic() + 2.5
            hud_ready = False
            while time.monotonic() < hud_deadline:
                if hud_proc.poll() is not None:
                    break
                if HUD_LOG_PATH.is_file():
                    try:
                        with HUD_LOG_PATH.open("r", encoding="utf-8", errors="replace") as fh:
                            fh.seek(start_log_size)
                            if "[hud] ready" in fh.read():
                                hud_ready = True
                                break
                    except OSError:
                        pass
                time.sleep(0.15)
            if hud_proc.poll() is not None:
                hud_status = f"启动失败 (code={hud_proc.returncode}, 详见 {HUD_LOG_PATH})"
                print(f"[launcher] HUD 进程异常退出: {hud_status}", file=sys.stderr, flush=True)
                print(_tail_lines(HUD_LOG_PATH), file=sys.stderr, flush=True)
            elif hud_ready:
                hud_status = "已启动 (透明穿透 + 全局热键 + 托盘改绑；支持窗口/无边框全屏)"
            else:
                hud_status = "启动中 (透明穿透 + 全局热键；支持窗口/无边框全屏)"

        bindings = load_hotkey_bindings()
        print("\n" + "=" * 68, flush=True)
        print("引路人 · 生化危机 4 重制版实时引导已启动", flush=True)
        print(f"- 统一服务: {server_url} ({'复用现有' if reused_server else '已启动'})", flush=True)
        print(f"- RE4 遥测源: {_describe_telemetry_source(args.source)}", flush=True)
        print(f"- 风格化 HUD: {hud_status}", flush=True)
        print(
            f"- 全局热键: {bindings.progressive_guide}=L1→L2→L3+VLM | {bindings.toggle_collectibles}=全收集导航 | "
            f"{bindings.screen_analyze}=单独看图 | {bindings.quick_ask}=提问/纠偏 | {bindings.toggle_hud}=显隐HUD",
            flush=True,
        )
        print(f"- 后台日志: {SERVER_LOG_PATH} | {ADAPTER_LOG_PATH} | {HUD_LOG_PATH}", flush=True)
        print("- CLI 快捷: l1 / l2 / l3 | screen [问题] | /correct <纠偏> | <问题>", flush=True)
        print("            state | /mode auto|always|never | reset | quit", flush=True)
        print("=" * 68, flush=True)

        cli_cmd = [
            sys.executable,
            "-m",
            "core.guide_cli",
            "--game",
            "re4_remake",
            "--server",
            server_url,
            "--push-to-hud",
            "--hint-level",
            args.hint_level,
            "--screen-mode",
            args.screen_mode,
        ]
        if args.once:
            cli_cmd.extend(["--once", args.once])

        completed = subprocess.run(cli_cmd, cwd=str(REPO_ROOT))
        return int(completed.returncode)
    except KeyboardInterrupt:
        print("\n[launcher] 收到退出信号，正在关闭后台服务...")
        return 0
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        _stop_process(hud_proc, "hud_overlay")
        _stop_process(adapter_proc, "re4_adapter")
        _stop_process(server_proc, "server")
        for handle in log_handles:
            try:
                handle.close()
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
