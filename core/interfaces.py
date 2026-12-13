from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ValidationError

from core.models import HudHint, TelemetryFrame


HintLevel = Literal["direction", "approach", "walkthrough"]
ScreenMode = Literal["auto", "always", "never"]


def guide_scope(frame: TelemetryFrame | None) -> str | None:
    """Opaque adapter-defined boundary for dialogue, corrections and in-flight hints."""
    scope = (frame.extensions or {}).get("guide_scope") if frame else None
    return scope if isinstance(scope, str) and scope else None


class LocalAdvisory(BaseModel):
    """Current, game-specific advice that can be displayed without a model call."""

    title: str
    direction: str
    approach: str
    walkthrough: str
    direction_deg: float | None = None
    source_ref: str | None = None
    reminder: str | None = None
    reminder_title: str | None = None

    @classmethod
    def from_frame(cls, frame: TelemetryFrame | None) -> LocalAdvisory | None:
        value = (frame.extensions or {}).get("local_advisory") if frame is not None else None
        if isinstance(value, dict):
            try:
                return cls.model_validate(value)
            except ValidationError:
                return None
        return None

    def hint(self, game_id: str, level: HintLevel) -> HudHint:
        return HudHint(
            game_id=game_id, hint_level=level, title=self.title, body=getattr(self, level),
            direction_deg=self.direction_deg,
            source_ref=self.source_ref if level == "walkthrough" else None,
        )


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
