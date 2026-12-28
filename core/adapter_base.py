from __future__ import annotations
import inspect
import json
import math
import sys
from abc import ABC, abstractmethod
from importlib import import_module
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from core.interfaces import LocalAdvisory
from core.runtime_paths import ROOT, RUNTIME
from core.models import Capabilities, CoordSystem, HudHint, TelemetryFrame


GAMES_DIR = ROOT / "games"
USER_PLUGINS_DIR = RUNTIME / "plugins"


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


def _scan_manifest_root(root: Path, *, source_kind: str, discovered: dict[str, dict[str, Any]]) -> None:
    if not root.exists():
        return
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        manifest_path = entry / "manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            with manifest_path.open("r", encoding="utf-8") as handle:
                manifest_raw = json.load(handle)
            manifest = GameManifest.model_validate(manifest_raw)
        except Exception:
            if source_kind == "community":
                continue
            raise
        if manifest.game_id in discovered:
            continue

        theme_path = entry / "ui_theme.json"
        ui_theme: dict[str, Any] | None = None
        if theme_path.is_file():
            try:
                with theme_path.open("r", encoding="utf-8") as handle:
                    ui_theme = json.load(handle)
                if not isinstance(ui_theme, dict) or not isinstance(ui_theme.get("palette", {}), dict):
                    raise ValueError("Invalid theme")
            except (OSError, ValueError):
                if source_kind == "community":
                    continue
                raise

        discovered[manifest.game_id] = {
            "manifest": manifest.model_dump(mode="json"),
            "ui_theme": ui_theme,
            "directory": entry.name,
            "path": str(entry.resolve()),
            "source_kind": source_kind,
        }


def default_game_id(catalog):
    def priority(gid):
        entry = catalog[gid]
        desktop = entry["manifest"].get("desktop") or {}
        return (entry.get("source_kind") == "community", desktop.get("order", 99), gid)
    return min(catalog, key=priority, default=None)


def discover_manifests(games_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Dynamically scan games/*/manifest.json and user Tier-1 community plugins."""
    root = games_dir or GAMES_DIR
    discovered: dict[str, dict[str, Any]] = {}
    _scan_manifest_root(root, source_kind="builtin", discovered=discovered)
    include_community = games_dir is None or Path(games_dir).resolve() == GAMES_DIR.resolve()
    if include_community:
        _scan_manifest_root(USER_PLUGINS_DIR, source_kind="community", discovered=discovered)
    return discovered


def resolve_game_dir(game_id: str, games_dir: Path | None = None) -> Path | None:
    catalog = discover_manifests(games_dir)
    entry = catalog.get(game_id)
    if entry and entry.get("path"):
        return Path(entry["path"])
    root = games_dir or GAMES_DIR
    candidate = root / game_id
    return candidate if candidate.is_dir() else None


class BaseGameAdapter(ABC):
    """Abstract adapter contract implemented inside games/<game_id>/adapter.py."""

    game_id: str
    supports_voice_navigation = False

    def navigation_side_effects_allowed(self, frame: TelemetryFrame | None) -> bool:
        """Adapters must explicitly opt in and validate game-specific control ownership."""
        return False

    @staticmethod
    def decode_legacy_telemetry(text: str) -> dict[str, Any] | None:
        """Optional, strictly scoped decoder for an adapter's own legacy wire format."""
        return None

    @abstractmethod
    def transform(self, raw: dict[str, Any]) -> TelemetryFrame:
        """Convert game-specific raw payload into a standard TelemetryFrame v1.0."""

    def read_raw(self) -> dict[str, Any] | None:
        """Optional pull hook for file-bridge or polling adapters."""
        return None

    def poll_raw(self) -> dict[str, Any] | None:
        """Background server pull hook; override to enforce freshness or auto-discovery."""
        return self.read_raw()

    def answer_question(
        self,
        question: str,
        frame: TelemetryFrame | None,
        *,
        allow_side_effects: bool = False,
    ) -> HudHint | None:
        """Answer an explicit knowledge query without a screenshot or model call."""
        return None

    def answer_voice_question(
        self,
        question: str,
        frame: TelemetryFrame | None,
        *,
        allow_side_effects: bool = False,
    ) -> tuple[HudHint, str | None] | HudHint | None:
        """Optional voice fast-path hook returning a HudHint or (HudHint, spoken_text)."""
        hook = self.answer_question
        if "allow_side_effects" in inspect.signature(hook).parameters:
            return hook(question, frame, allow_side_effects=allow_side_effects)
        return hook(question, frame)

    def build_local_advisory(self, frame: TelemetryFrame) -> LocalAdvisory | None:
        return None

    def observe_frame(self, frame: TelemetryFrame) -> None:
        """Optional hook called on every ingested frame."""
        return None


def _ensure_root_on_sys_path() -> None:
    root_str = str(ROOT)
    if root_str not in sys.path:
        sys.path.append(root_str)


def _load_declared_adapter(game_id: str, entry: dict[str, Any], field_name: str) -> BaseGameAdapter | None:
    # Tier-1 community plugins are strictly data-only and never execute Python adapters.
    if entry.get("source_kind") == "community":
        return None
    name = entry["manifest"].get(field_name)
    if not name:
        return None
    _ensure_root_on_sys_path()
    module = import_module(f"games.{entry['directory']}.adapter")
    implementation = getattr(module, name)
    if not issubclass(implementation, BaseGameAdapter):
        raise TypeError(f"Invalid adapter '{name}' for {game_id}")
    return implementation()


def discover_push_adapters(games_dir: Path | None = None) -> dict[str, BaseGameAdapter]:
    adapters: dict[str, BaseGameAdapter] = {}
    for game_id, entry in discover_manifests(games_dir or GAMES_DIR).items():
        adapter = _load_declared_adapter(game_id, entry, "raw_push_adapter")
        if adapter is not None:
            adapters[game_id] = adapter
    return adapters


def discover_poll_adapters(games_dir: Path | None = None) -> dict[str, tuple[BaseGameAdapter, float]]:
    adapters: dict[str, tuple[BaseGameAdapter, float]] = {}
    for game_id, entry in discover_manifests(games_dir or GAMES_DIR).items():
        adapter = _load_declared_adapter(game_id, entry, "poll_adapter")
        if adapter is None:
            continue
        raw_interval = entry["manifest"].get("poll_interval_sec", 0.25)
        try:
            interval = float(raw_interval)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid poll_interval_sec '{raw_interval}' for {game_id}") from exc
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError(f"Invalid poll_interval_sec '{raw_interval}' for {game_id}")
        adapters[game_id] = (adapter, interval)
    return adapters
