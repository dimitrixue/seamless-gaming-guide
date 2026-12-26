"""Optional manifest-discovered, pure local policies. No game-specific branches."""
from __future__ import annotations

import logging
import inspect
from functools import lru_cache
import importlib
import json
from pathlib import Path
import re
from typing import Any, Callable

from pydantic import BaseModel, Field

from core.adapter_base import GAMES_DIR
from core.freshness import is_frame_fresh, telemetry_timeout
from core.models import HudHint, TelemetryFrame
from core.poi_matcher import SpatialAnchor


class LocalAdvisory(BaseModel):
    tiers: dict[str, HudHint]
    body_templates: dict[str, str] = Field(default_factory=dict)
    target_poi_id: str | None = None
    spatial_anchors: dict[str, SpatialAnchor] = Field(default_factory=dict)

    def bundle(self, frame: TelemetryFrame, session_id: str | None = None) -> dict[str, Any]:
        return {
            "game_id": frame.game_id, "session_id": session_id or frame.game_id,
            "tiers": {level: {"hud_hint": hint.model_dump(mode="json"),
                               "body_template": self.body_templates.get(level)} for level, hint in self.tiers.items()},
            "target_poi_id": self.target_poi_id,
            "spatial_anchors": {key: anchor.model_dump(mode="json") for key, anchor in self.spatial_anchors.items()},
            "llm_metrics": {"latency_ms": 0, "total_tokens": 0, "source": "local_advisory"},
            "context_summary": {"zone_display_name": frame.region.zone_name if frame.region else None,
                                "source": "local_advisory"},
        }


@lru_cache(maxsize=32)
def _manifest(games_dir: Path, game_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[a-z0-9_\-]+", game_id):
        raise ValueError("Invalid game identifier")
    path = games_dir / game_id / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


@lru_cache(maxsize=32)
def load_hook(games_dir: Path, game_id: str, field: str = "local_advisory") -> Callable | None:
    spec = _manifest(games_dir, game_id).get(field)
    if not spec:
        return None
    if not re.fullmatch(r"[a-z0-9_]+:[a-z0-9_]+", spec):
        raise ValueError("Invalid game hook")
    module, name = spec.split(":")
    return getattr(importlib.import_module(f"games.{game_id}.{module}"), name)


def build_local_advisory(frame: TelemetryFrame | None, query: str = "", *, games_dir: Path = GAMES_DIR) -> LocalAdvisory | None:
    if frame is None:
        return None
    try:
        if frame.source and frame.source.adapter == "demo_replay":
            hints = (frame.extensions or {}).get("replay_hints") or {}
            return LocalAdvisory(tiers={
                level: HudHint(game_id=frame.game_id, hint_level=level,
                               title=hints["title"], body=hints[level])
                for level in ("direction", "approach", "walkthrough")
            })
        timeout = telemetry_timeout(_manifest(games_dir, frame.game_id))
        if not is_frame_fresh(frame, timeout):
            return None
        hook = load_hook(games_dir, frame.game_id)
        if not hook:
            return None
        value = hook(frame, query=query) if "query" in inspect.signature(hook).parameters else hook(frame)
        if value is None:
            return None
        result = value if isinstance(value, LocalAdvisory) else LocalAdvisory.model_validate(value)
        if set(result.tiers) != {"direction", "approach", "walkthrough"}:
            raise ValueError("Invalid advisory tiers")
        if any(hint.game_id != frame.game_id or hint.hint_level != level for level, hint in result.tiers.items()):
            raise ValueError("Mismatched advisory metadata")
        return result
    except Exception as exc:
        # Hooks may raise arbitrary exceptions. Do not log player input or raw telemetry.
        logging.warning("Local advisory failed for %s (%s)", frame.game_id, type(exc).__name__)
        return None
