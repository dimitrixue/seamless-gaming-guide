"""File IPC -> standard adapter -> shared 17890 gateway; no private HTTP server."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sqlite3

from jsonschema import ValidationError
from aiohttp import ClientError, ClientSession, ClientTimeout

from core.freshness import is_frame_fresh, telemetry_timeout
from games.slime_rancher2.adapter import SlimeRancher2Adapter

RUNTIME = Path(__file__).resolve().parents[2] / "data" / "runtime"
TIMEOUT = telemetry_timeout(json.loads(Path(__file__).with_name("manifest.json").read_text(encoding="utf-8")))


def snapshot_path() -> Path:
    override = os.environ.get("SR2_BRIDGE_SNAPSHOT_PATH")
    return Path(override) if override else Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local")) / "YinLuRen" / "sr2" / "snapshot.json"


def fresh(timestamp: str | None) -> bool:
    return is_frame_fresh(timestamp, TIMEOUT)


class ObservationStore:
    """One writer per stream. SQLite connections stay on the worker that opened them."""

    def __init__(self, path: Path):
        self.path = path
        self.initialized = False

    def record(self, save: str, scene: str | None, pods: dict) -> None:
        if not self.initialized:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path)
        try:
            if not self.initialized:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS observations (save_key TEXT, game_id TEXT, scene TEXT, "
                    "blueprint TEXT, x REAL, y REAL, z REAL, opened INTEGER, captured_at TEXT, PRIMARY KEY(save_key,game_id))"
                )
                self.initialized = True
            with connection:
                connection.executemany(
                    "INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(save_key,game_id) "
                    "DO UPDATE SET scene=excluded.scene,blueprint=excluded.blueprint,x=excluded.x,y=excluded.y,"
                    "z=excluded.z,opened=excluded.opened,captured_at=excluded.captured_at",
                    ((save, row["game_id"], scene, row["blueprint"], point["x"], point["y"], point["z"],
                      int(row["opened"]), pods["captured_at"])
                     for row in pods["items"] if (point := row["position"]) and any(point[k] for k in ("x", "y", "z"))),
                )
        finally:
            connection.close()


def record_observations(raw: dict, path: Path) -> None:
    """Standalone import for an untrusted historical snapshot."""
    frame, pods = SlimeRancher2Adapter().transform_with_observations(raw)
    if pods and frame.extensions.get("save_key"):
        ObservationStore(path).record(frame.extensions["save_key"], frame.extensions["unity_scene"], pods)


def read_snapshot(path: Path) -> dict:
    with path.open("rb") as handle:
        data = handle.read(262145)
    if len(data) > 262144:
        raise ValueError("Snapshot exceeds 256 KiB")
    raw = json.loads(data.decode("utf-8-sig"))
    if not isinstance(raw, dict) or raw.get("protocolVersion") != 2:
        raise ValueError("Expected an SR2 protocol 2 snapshot")
    return raw


async def stream(path: Path, server: str, *, stop: asyncio.Event | None = None) -> None:
    adapter = SlimeRancher2Adapter()
    observations = ObservationStore(RUNTIME / "sr2-pod-observations.sqlite3")
    last_timestamp = None
    last_sample = None
    next_warning = 0
    async with ClientSession(timeout=ClientTimeout(total=2), trust_env=False) as client:
        while stop is None or not stop.is_set():
            try:
                raw = await asyncio.to_thread(read_snapshot, path)
                if fresh(raw.get("capturedAtUtc")) and raw["capturedAtUtc"] != last_timestamp:
                    frame, pods = adapter.transform_with_observations(raw)
                    async with client.post(server.rstrip("/") + "/api/v1/telemetry", json=frame.model_dump(mode="json")) as response:
                        response.raise_for_status()
                        last_timestamp = raw["capturedAtUtc"]
                    save = frame.extensions.get("save_key")
                    if pods and save and (pods["captured_at"], save) != last_sample:
                        await asyncio.to_thread(observations.record, save, frame.extensions["unity_scene"], pods)
                        last_sample = (pods["captured_at"], save)
            except (OSError, ValueError, ValidationError, OverflowError, ClientError, TimeoutError, sqlite3.Error) as error:
                now = asyncio.get_running_loop().time()
                if now >= next_warning:
                    print(f"[sr2] Waiting for fresh file IPC / shared service: {type(error).__name__}", flush=True)
                    next_warning = now + 10
            await asyncio.sleep(0.25)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, default=snapshot_path())
    parser.add_argument("--server", default="http://127.0.0.1:17890")
    args = parser.parse_args()
    asyncio.run(stream(args.snapshot, args.server))


if __name__ == "__main__":
    main()
