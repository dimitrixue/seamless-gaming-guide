"""Interactive live coordinate recorder & launcher for The Long Stretch railway tunnel escape demo.

Usage:
    python -m games.gta5.tools.record_escape_route
    python -m games.gta5.tools.record_escape_route --activate
    python -m games.gta5.tools.record_escape_route --deactivate
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
import urllib.error
import urllib.request
from typing import Any

from games.gta5.demo_routes import (
    CONTROL_STATE_PATH,
    CUSTOM_ROUTE_PATH,
    activate_long_stretch_escape,
    deactivate_long_stretch_escape,
    make_recorded_waypoint,
    save_custom_route,
)

STAGE_MENU: dict[str, tuple[str, str]] = {
    "1": ("after_heli", "平台/楼梯出口"),
    "2": ("street_pickup", "街口取车区"),
    "3": ("to_rail_dirt", "土路/铁路转弯点"),
    "4": ("enter_tunnel", "铁路隧道入口"),
    "5": ("wait_clear", "隧道深处等待点"),
}


def read_live_position(server_url: str = "http://127.0.0.1:17890") -> tuple[float, float, float] | None:
    try:
        with urllib.request.urlopen(f"{server_url.rstrip('/')}/api/v1/state/gta5", timeout=1.5) as resp:
            data = json.load(resp)
        pos = ((data.get("frame") or {}).get("pose") or {}).get("position")
        if isinstance(pos, dict) and all(k in pos for k in ("x", "y", "z")):
            return float(pos["x"]), float(pos["y"]), float(pos["z"])
    except (OSError, ValueError, urllib.error.URLError):
        pass

    temp_candidates = [
        Path(tempfile.gettempdir()) / "gtav_ai_telemetry.json",
        Path.home() / "AppData" / "Local" / "Temp" / "gtav_ai_telemetry.json",
    ]
    for path in temp_candidates:
        try:
            if not path.is_file():
                continue
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            loc = raw.get("location") or {}
            if all(k in loc for k in ("x", "y", "z")):
                return float(loc["x"]), float(loc["y"]), float(loc["z"])
        except (OSError, ValueError):
            continue
    return None


def read_live_session(server_url: str = "http://127.0.0.1:17890") -> str | None:
    try:
        with urllib.request.urlopen(f"{server_url.rstrip('/')}/api/v1/state/gta5", timeout=1.5) as resp:
            data = json.load(resp)
        ext = (data.get("extensions") or (data.get("frame") or {}).get("extensions") or {})
        sid = ext.get("source_session") or ext.get("waypoint_session")
        if isinstance(sid, str) and sid.strip():
            return sid.strip()
    except (OSError, ValueError, urllib.error.URLError):
        pass
    return None


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="《误入陷阱》铁路隧道撤离路线实时录点与启动工具")
    parser.add_argument("--server", default="http://127.0.0.1:17890", help="统一服务端地址")
    parser.add_argument("--activate", action="store_true", help="立即启动固定撤离路线引导并退出")
    parser.add_argument("--deactivate", action="store_true", help="关闭固定撤离路线引导并退出")
    args = parser.parse_args(argv)

    if args.activate:
        sid = read_live_session(args.server)
        if not sid:
            print("[错误] 无法获取当前游戏会话标识，请先启动游戏与引路人服务后再激活撤离引导。", flush=True)
            return 1
        activate_long_stretch_escape(source_session=sid)
        print(f"已启动《误入陷阱》固定撤离路线引导 -> {CONTROL_STATE_PATH}", flush=True)
        return 0
    if args.deactivate:
        deactivate_long_stretch_escape()
        print(f"已关闭《误入陷阱》固定撤离路线引导 -> {CONTROL_STATE_PATH}", flush=True)
        return 0

    points: list[dict[str, Any]] = []
    print("=== 《误入陷阱》铁路隧道固定撤离路线 · 实走录点器 ===", flush=True)
    print("请在游戏跑到对应位置后，在终端输入数字回车记录：", flush=True)
    for k, (_, desc) in STAGE_MENU.items():
        print(f"  [{k}] 记录：{desc}", flush=True)
    print("  [u] 撤销上一个点   [s] 保存路线   [g] 立即启动撤离引导   [x] 关闭撤离引导   [q] 退出", flush=True)

    while True:
        try:
            choice = input("\n指令 [1-5 / u / s / g / x / q]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            break
        if choice == "q":
            break
        if choice == "g":
            sid = read_live_session(args.server)
            if not sid:
                print("[错误] 无法获取当前游戏会话标识，请先确认游戏和引路人服务正在运行。", flush=True)
                continue
            activate_long_stretch_escape(source_session=sid)
            print("[OK] 已启动固定撤离路线引导（游戏内亦可按 F9 输入「启动撤离」）。", flush=True)
            continue
        if choice == "x":
            deactivate_long_stretch_escape()
            print("[OK] 已关闭固定撤离路线引导。", flush=True)
            continue
        if choice == "u":
            if points:
                removed = points.pop()
                print(f"[撤销] 已移除：{removed['label']} ({removed['x']}, {removed['y']}, {removed['z']})", flush=True)
            else:
                print("[提示] 当前还没有录点。", flush=True)
            continue
        if choice == "s":
            if not points:
                print("[提示] 请先至少记录 1 个坐标点再保存。", flush=True)
                continue
            saved = save_custom_route(points)
            print(f"[保存成功] 已写入 {len(points)} 个路点到 {saved}", flush=True)
            continue
        if choice in STAGE_MENU:
            stage_key, desc = STAGE_MENU[choice]
            xyz = read_live_position(args.server)
            if xyz is None:
                print("[错误] 无法读取实时游戏坐标，请先确认游戏和引路人服务正在运行。", flush=True)
                continue
            custom_name = input(f"可选自定义点名称（回车默认「{desc}」）: ").strip()
            wp = make_recorded_waypoint(
                xyz[0],
                xyz[1],
                xyz[2],
                stage_hint=stage_key,
                custom_label=custom_name or None,
                index=len(points) + 1,
            )
            points.append(wp)
            save_custom_route(points)
            print(
                f"[已记录 #{len(points)}] {wp['label']} @ ({wp['x']:.2f}, {wp['y']:.2f}, {wp['z']:.2f}) -> 已暂存到 {CUSTOM_ROUTE_PATH.name}",
                flush=True,
            )
            continue
        print("[提示] 无效指令，请输入 1-5、u、s、g、x 或 q。", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
