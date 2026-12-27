from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import time
from typing import Any, Awaitable, Callable

from core.models import TelemetryFrame


Subscriber = Callable[[dict[str, Any]], Awaitable[None]]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class _GameMetrics:
    total_frames: int = 0
    last_received_mono: float = 0.0
    last_received_iso: str | None = None
    timestamps_mono: deque[float] = field(default_factory=lambda: deque(maxlen=40))

    def record(self, now_mono: float) -> None:
        self.total_frames += 1
        self.last_received_mono = now_mono
        self.last_received_iso = _utc_now_iso()
        self.timestamps_mono.append(now_mono)

    def hz(self, now_mono: float) -> float:
        recent = [ts for ts in self.timestamps_mono if now_mono - ts <= 5.0]
        if len(recent) < 2:
            return 0.0
        span = recent[-1] - recent[0]
        if span <= 0:
            return 0.0
        return round((len(recent) - 1) / span, 2)


class StateHub:
    """In-memory game-agnostic telemetry state hub and semantic event stream."""

    def __init__(self, max_events: int = 200, low_health_threshold: float = 0.30) -> None:
        self.latest_frames: dict[str, TelemetryFrame] = {}
        self.active_game_id: str | None = None
        self._metrics: dict[str, _GameMetrics] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._subscribers: set[Subscriber] = set()
        self._low_health_threshold = low_health_threshold
        self._low_health_active: dict[str, bool] = {}

    def subscribe(self, callback: Subscriber) -> None:
        self._subscribers.add(callback)

    def unsubscribe(self, callback: Subscriber) -> None:
        self._subscribers.discard(callback)

    def forget_game(self, game_id: str) -> None:
        self.latest_frames.pop(game_id, None)
        self._metrics.pop(game_id, None)
        self._low_health_active.pop(game_id, None)
        if self.active_game_id == game_id:
            self.active_game_id = None

    def frame_is_recent(self, game_id: str, max_age_sec: float = 5.0) -> bool:
        metrics = self._metrics.get(game_id)
        return metrics is not None and time.monotonic() - metrics.last_received_mono <= max_age_sec

    async def _broadcast(self, message: dict[str, Any]) -> None:
        if not self._subscribers:
            return
        dead: list[Subscriber] = []
        for sub in list(self._subscribers):
            try:
                await sub(message)
            except Exception:
                dead.append(sub)
        for sub in dead:
            self._subscribers.discard(sub)

    def _emit_event(
        self,
        game_id: str,
        event_type: str,
        summary: str,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event = {
            "timestamp": _utc_now_iso(),
            "game_id": game_id,
            "type": event_type,
            "summary": summary,
            "data": data or {},
        }
        self._events.append(event)
        return event

    def _detect_events(self, prev: TelemetryFrame | None, curr: TelemetryFrame) -> list[dict[str, Any]]:
        emitted: list[dict[str, Any]] = []
        gid = curr.game_id

        if prev is None:
            emitted.append(
                self._emit_event(
                    gid,
                    "GAME_CONNECTED",
                    f"{gid} connected",
                    {"adapter": curr.source.adapter if curr.source else None},
                )
            )
        else:
            prev_zone = (prev.region.zone_id, prev.region.zone_name, prev.region.chapter) if prev.region else None
            curr_zone = (curr.region.zone_id, curr.region.zone_name, curr.region.chapter) if curr.region else None
            if curr.region and curr_zone != prev_zone:
                emitted.append(
                    self._emit_event(
                        gid,
                        "REGION_CHANGED",
                        f"Entered {curr.region.zone_name or curr.region.zone_id}",
                        curr.region.model_dump(mode="json"),
                    )
                )

            prev_obj = (prev.objective.current_id, prev.objective.current_text) if prev.objective else None
            curr_obj = (curr.objective.current_id, curr.objective.current_text) if curr.objective else None
            if curr.objective and curr_obj != prev_obj and (curr.objective.current_text or curr.objective.current_id):
                emitted.append(
                    self._emit_event(
                        gid,
                        "OBJECTIVE_CHANGED",
                        f"Objective: {curr.objective.current_text or curr.objective.current_id}",
                        curr.objective.model_dump(mode="json"),
                    )
                )

            prev_combat = prev.session.in_combat if prev.session else None
            curr_combat = curr.session.in_combat if curr.session else None
            if curr_combat is not None and curr_combat != prev_combat:
                emitted.append(
                    self._emit_event(
                        gid,
                        "COMBAT_ENTERED" if curr_combat else "COMBAT_EXITED",
                        "Combat started" if curr_combat else "Combat ended",
                    )
                )

        ratio = curr.vitals.health_ratio if curr.vitals else None
        if ratio is not None:
            is_low = ratio <= self._low_health_threshold
            was_low = self._low_health_active.get(gid, False)
            if is_low and not was_low:
                emitted.append(
                    self._emit_event(
                        gid,
                        "LOW_HEALTH",
                        f"Low health ({ratio * 100:.0f}%)",
                        {"health_ratio": ratio},
                    )
                )
            self._low_health_active[gid] = is_low

        return emitted

    async def ingest(self, frame: TelemetryFrame) -> list[dict[str, Any]]:
        """Store validated frame, update metrics, emit generic events, and broadcast."""
        now_mono = time.monotonic()
        prev = self.latest_frames.get(frame.game_id)
        self.latest_frames[frame.game_id] = frame
        self.active_game_id = frame.game_id

        metrics = self._metrics.setdefault(frame.game_id, _GameMetrics())
        metrics.record(now_mono)

        events = self._detect_events(prev, frame)
        await self._broadcast({"type": "telemetry", "payload": frame.model_dump(mode="json")})
        for event in events:
            await self._broadcast({"type": "event", "payload": event})
        return events

    async def publish_hud_hint(self, hint_payload: dict[str, Any]) -> None:
        await self._broadcast({"type": "hud_hint", "payload": hint_payload})

    async def publish_guide_log(self, log_payload: dict[str, Any]) -> None:
        await self._broadcast({"type": "guide_log", "payload": log_payload})

    async def publish_desktop_event(self, event_type: str, payload: dict[str, Any]) -> None:
        await self._broadcast({"type": event_type, "payload": payload})

    def get_events(self, game_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        items = list(self._events)
        if game_id:
            items = [item for item in items if item["game_id"] == game_id]
        return items[-max(1, limit) :]

    def health_snapshot(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        games_status = {}
        for gid, metrics in self._metrics.items():
            age = round(max(0.0, now_mono - metrics.last_received_mono), 2)
            games_status[gid] = {
                "connected": age <= 5.0,
                "total_frames": metrics.total_frames,
                "hz": metrics.hz(now_mono),
                "last_seen_age_sec": age,
                "last_received_at": metrics.last_received_iso,
            }
        return {
            "status": "ok",
            "active_game_id": self.active_game_id,
            "connected_games": games_status,
            "subscriber_count": len(self._subscribers),
        }
