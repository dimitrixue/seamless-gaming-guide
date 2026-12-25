from __future__ import annotations

import json
from abc import ABC, abstractmethod
from importlib import import_module
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from core.interfaces import LocalAdvisory
from core.models import Capabilities, CoordSystem, HudHint, TelemetryFrame


GAMES_DIR = Path(__file__).resolve().parent.parent / "games"


class GameManifest(BaseModel):
    """Metadata descriptor loaded from games/<game_id>/manifest.json."""

    model_config = ConfigDict(extra="allow")

    game_id: str = Field(min_length=1, pattern=r"^[a-z0-9_\-]+$")
    display_name: str = Field(min_length=1)
    engine: str = Field(min_length=1)
    adapter_type: str = Field(min_length=1)
    transport: str = Field(min_length=1)
    coord_system: CoordSystem
    capabilities: Capabilities
    status: str = "scaffold"
    notes: str | None = None


def discover_manifests(games_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Dynamically scan games/*/manifest.json without hardcoding any game list."""
    root = games_dir or GAMES_DIR
    discovered: dict[str, dict[str, Any]] = {}
    if not root.exists():
        return discovered

    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        manifest_path = entry / "manifest.json"
        if not manifest_path.is_file():
            continue
        with manifest_path.open("r", encoding="utf-8") as handle:
            manifest_raw = json.load(handle)
        manifest = GameManifest.model_validate(manifest_raw)

        theme_path = entry / "ui_theme.json"
        ui_theme: dict[str, Any] | None = None
        if theme_path.is_file():
            with theme_path.open("r", encoding="utf-8") as handle:
                ui_theme = json.load(handle)

        discovered[manifest.game_id] = {
            "manifest": manifest.model_dump(mode="json"),
            "ui_theme": ui_theme,
            "directory": entry.name,
        }
    return discovered


class BaseGameAdapter(ABC):
    """Abstract adapter contract implemented inside games/<game_id>/adapter.py."""

    game_id: str

    @abstractmethod
    def transform(self, raw: dict[str, Any]) -> TelemetryFrame:
        """Convert game-specific raw payload into a standard TelemetryFrame v1.0."""

    def read_raw(self) -> dict[str, Any] | None:
        """Optional pull hook for file-bridge or polling adapters."""
        return None

    def answer_question(
        self,
        question: str,
        frame: TelemetryFrame | None,
        *,
        allow_side_effects: bool = True,
    ) -> HudHint | None:
        """Answer an explicit knowledge query without a screenshot or model call."""
        return None

    def build_local_advisory(self, frame: TelemetryFrame) -> LocalAdvisory | None:
        return None

    def observe_frame(self, frame: TelemetryFrame) -> None:
        """Optional hook called on every ingested frame (including pre-transformed file-bridge frames)."""
        return None


def discover_push_adapters(games_dir: Path) -> dict[str, BaseGameAdapter]:
    adapters: dict[str, BaseGameAdapter] = {}
    for game_id, entry in discover_manifests(games_dir).items():
        name = entry["manifest"].get("raw_push_adapter")
        if not name:
            continue
        module = import_module(f"games.{entry['directory']}.adapter")
        implementation = getattr(module, name)
        if not issubclass(implementation, BaseGameAdapter):
            raise TypeError(f"Invalid push adapter '{name}' for {game_id}")
        adapters[game_id] = implementation()
    return adapters
