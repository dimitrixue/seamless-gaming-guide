"""Replay four sanitized sample frames into the local unified guide."""
import argparse
from datetime import datetime, timezone
import json
import math
import time
from urllib.request import Request, ProxyHandler, build_opener

from core.adapter_base import GAMES_DIR
from core.models import validate_telemetry_dict

ORDER = ("re4_remake", "gta5", "slime_rancher2", "bannerlord2")
URL = "http://127.0.0.1:17890/api/v1/telemetry"


def frames():
    for game in ORDER:
        path = GAMES_DIR / game / "fixtures/demo_replay.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        frame = validate_telemetry_dict(data)
        if frame.game_id != game or not frame.source or frame.source.adapter != "demo_replay":
            raise ValueError(f"Invalid replay fixture: {path}")
        yield data


def replay(interval=4.0, manual=False, url=URL):
    client = build_opener(ProxyHandler({}))
    for index, data in enumerate(list(frames())):
        if index:
            if manual:
                input("按 Enter 切换到下一款游戏…")
            else:
                time.sleep(interval)
        data["timestamp"] = datetime.now(timezone.utc).isoformat()
        req = Request(url, json.dumps(data).encode(), {"Content-Type": "application/json"})
        with client.open(req, timeout=4) as response:
            if not json.load(response).get("ok"):
                raise RuntimeError("遥测服务未确认接收")
        print(f"[{index+1}/{len(ORDER)}] {data['game_id']} · Alt+G 指引 / Alt+H 收集", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=4.0)
    parser.add_argument("--manual", action="store_true")
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval 必须为正数")
    try:
        replay(args.interval, args.manual)
    except OSError as exc:
        raise SystemExit(f"请检查 start_guide_unified.bat 和本地遥测服务：{exc}") from exc
