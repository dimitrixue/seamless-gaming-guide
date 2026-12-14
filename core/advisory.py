"""Optional manifest-discovered, pure local policies. No game-specific branches."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import importlib
import json
from pathlib import Path
import re
from typing import Any, Callable

from pydantic import BaseModel, Field

from core.adapter_base import GAMES_DIR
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
def _load_hook(games_dir: Path, game_id: str) -> Callable | None:
    if not re.fullmatch(r"[a-z0-9_\-]+", game_id):
        return None
    manifest_path = games_dir / game_id / "manifest.json"
    if not manifest_path.is_file():
        return None
    spec = json.loads(manifest_path.read_text(encoding="utf-8")).get("local_advisory")
    if not spec or not re.fullmatch(r"[a-z_]+:[a-z_]+", spec):
        return None
    module, name = spec.split(":")
    return getattr(importlib.import_module(f"games.{game_id}.{module}"), name)


def build_local_advisory(frame: TelemetryFrame | None, query: str = "", *, games_dir: Path = GAMES_DIR) -> LocalAdvisory | None:
    if frame is None:
        return None
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(frame.timestamp)).total_seconds()
        if not -2 <= age <= 2:
            return None
        hook = _load_hook(games_dir, frame.game_id)
        value = hook(frame, query=query) if hook else None
        if value is None:
            return None
        result = value if isinstance(value, LocalAdvisory) else LocalAdvisory.model_validate(value)
        if set(result.tiers) != {"direction", "approach", "walkthrough"}:
            return None
        if any(hint.game_id != frame.game_id or hint.hint_level != level for level, hint in result.tiers.items()):
            return None
        return result
    except (ImportError, AttributeError, TypeError, ValueError, OSError):
        return None
