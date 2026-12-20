from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from core.models import HudHint, TelemetryFrame


HintLevel = Literal["direction", "approach", "walkthrough"]
ScreenMode = Literal["auto", "always", "never"]


@dataclass
class GuideRequest:
    game_id: str
    question: str
    hint_level: HintLevel = "direction"
    player_correction: str | None = None
    include_screen: bool | None = None
    screen_mode: ScreenMode = "auto"
    image_path: str | None = None
    image_base64: str | None = None
    session_id: str | None = None
    push_to_hud: bool = False
    default_navigation: bool = False
    web_search: bool = False
    voice: bool = False
    recent_hud_hint: str | None = None


class ScreenPerceptionProtocol(Protocol):
    """On-demand single-frame screen capture and OCR/VLM perception (WBS 1.2)."""

    async def capture_and_analyze(self, game_id: str, prompt: str) -> dict[str, Any]:
        ...


class KnowledgeBaseProtocol(Protocol):
    """Structured per-game guide & POI retriever (WBS 2.x)."""

    async def retrieve(self, frame: TelemetryFrame, query: str, limit: int = 5) -> list[dict[str, Any]]:
        ...


class GuideAgentProtocol(Protocol):
    """Anti-spoiler progressive guide agent (AGENTS.md Section II)."""

    async def answer(self, request: GuideRequest, frame: TelemetryFrame | None) -> HudHint:
        ...


class HudOverlayProtocol(Protocol):
    """Theme-adaptive transparent click-through HUD renderer (WBS 1.4)."""

    async def apply_theme(self, game_id: str, ui_theme: dict[str, Any]) -> None:
        ...

    async def render_hint(self, hint: HudHint) -> None:
        ...
