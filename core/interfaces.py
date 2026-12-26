from __future__ import annotations

from dataclasses import dataclass
import sys
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ValidationError

from core.models import HudHint, TelemetryFrame


HintLevel = Literal["direction", "approach", "walkthrough"]
ScreenMode = Literal["auto", "always", "never"]

DEFAULT_GUIDE_QUESTION = "结合我当前位置、状态与目标，给出当前最关键的指引。"
DEFAULT_PROGRESSIVE_QUESTION = "结合当前实时遥测与进度上下文，给出当前阶段由浅入深的 L1 方向、L2 思路与 L3 分步指引。"


def guide_scope(frame: TelemetryFrame | None) -> str | None:
    """Opaque adapter-defined boundary for dialogue, corrections and in-flight hints."""
    scope = (frame.extensions or {}).get("guide_scope") if frame else None
    return scope if isinstance(scope, str) and scope else None


def safe_print(
    *args: Any,
    sep: str = " ",
    end: str = "\n",
    file: Any = None,
    flush: bool = False,
) -> None:
    """Print log lines safely on narrow-encoding streams (e.g. Windows cp1252)."""
    stream = sys.stdout if file is None else file
    if stream is None:
        return
    text = sep.join(str(a) for a in args)
    try:
        print(text, end=end, file=stream, flush=flush)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "ascii"
        try:
            safe_text = text.encode(enc, errors="backslashreplace").decode(enc, errors="replace")
            safe_end = end.encode(enc, errors="backslashreplace").decode(enc, errors="replace")
        except LookupError:
            safe_text = text.encode("ascii", errors="backslashreplace").decode("ascii")
            safe_end = end.encode("ascii", errors="backslashreplace").decode("ascii")
        print(safe_text, end=safe_end, file=stream, flush=flush)


class LocalAdvisory(BaseModel):
    """Current, game-specific advice attached on frame extensions without a model call."""

    title: str
    title_direction: str | None = None
    direction: str
    approach: str
    walkthrough: str
    direction_deg: float | None = None
    source_ref: str | None = None
    reminder: str | None = None
    reminder_title: str | None = None
    reminder_kind: str | None = None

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
        chosen_title = (self.title_direction or self.title) if level == "direction" else self.title
        return HudHint(
            game_id=game_id,
            hint_level=level,
            title=chosen_title,
            body=getattr(self, level),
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
    voice: bool = False
    recent_hud_hint: str | None = None
    expected_guide_scope: str | None = None
    web_search: bool = False
    default_navigation: bool = False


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
