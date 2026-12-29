"""Desktop UI REST API, WebSocket bridge, and static WebView2 frontend routes."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import threading
import io
import json
import os
import re
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Any

from aiohttp import web

from core.adapter_base import default_game_id, discover_manifests
from core.companion_config import (
    MODES,
    PERSONAS,
    CompanionConfig,
    feedback as record_feedback,
    recent_feedback,
)
from core.hotkeys import load_hotkey_bindings
from core.hud_status import (
    build_css_theme,
    read_hud_status,
    safe_css_color,
    safe_dynamic_css_map,
    serialize_chips_for_web,
)
from core.llm_client import (
    LlmConfig,
    load_llm_config,
    save_llm_config,
    test_connection,
    validate_endpoint,
)
from core.plugin_packs import (
    MAX_ZIP_BYTES,
    install_tier1_zip,
    remove_tier1_plugin,
)
from core.poi_matcher import completed_item_ids, resolve_zone_display_name
from core.process_watch import running_games
from core.runtime_paths import ROOT, RUNTIME
from core.state_hub import StateHub
from core.voice import VoiceSettings, fresh_frame
from core.voice_tts import (
    TTS_PRESETS,
    VOICE_OPTIONS,
    TtsConfig,
    active_tts_engine_info,
    can_auto_deepseek,
    load_tts_config,
    save_tts_config,
    test_tts_connection,
    validate_tts_config,
)
from core.wiki import clear_caches as clear_wiki_caches, library, stage_questions, stage_tips

PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "id": "deepseek",
        "name": "DeepSeek",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-chat",
        "note": "中文攻略与快速响应首选",
    },
    {
        "id": "openai",
        "name": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "note": "标准 OpenAI 接口（兼容 GPT-4o / GPT-5 / 推理系列）",
    },
    {
        "id": "gemini",
        "name": "Gemini (OpenAI 兼容)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-3.8-flash",
        "note": "支持图文多模态（可切换 gemini-4-hydrogen 等）",
    },
    {
        "id": "siliconflow",
        "name": "硅基流动 SiliconFlow",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-72B-Instruct",
        "note": "国内高速聚合路由",
    },
    {
        "id": "zhipu",
        "name": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
        "note": "低延迟中文模型",
    },
    {
        "id": "ollama",
        "name": "本地 Ollama",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
        "note": "免 API Key 纯离线运行",
    },
]

GITHUB_ISSUES_URL = "https://github.com/dimitrixue/seamless-gaming-guide/issues"


def _requested_config(payload):
    if not isinstance(payload, dict):
        raise ValueError("配置必须为对象")
    current = load_llm_config()
    base = str(payload.get("base_url", current.base_url) or "").strip().rstrip("/")
    key = payload.get("api_key")
    if key is None or str(key).strip() == "__KEEP__":
        # Stored credentials belong only to the endpoint they were saved for.
        key = current.api_key if base == current.base_url.rstrip("/") else None
    effort = payload.get("reasoning_effort", current.reasoning_effort)
    if effort not in (None, "off", "low", "high", "max"):
        raise ValueError("无效的推理强度")
    return validate_endpoint(
        LlmConfig(
            api_key=str(key or "").strip() or None,
            base_url=base,
            model=str(payload.get("model", current.model) or "").strip(),
            reasoning_effort=None if effort == "off" else effort,
        )
    )


def _requested_tts_config(payload):
    if not isinstance(payload, dict):
        raise ValueError("语音配置必须为对象")
    current = load_tts_config()
    doubao_endpoint = str(
        payload.get("doubao_endpoint", current.doubao_endpoint) or ""
    ).strip().rstrip("/")
    same_doubao_ep = doubao_endpoint == current.doubao_endpoint.rstrip("/")
    openai_endpoint = str(
        payload.get("openai_endpoint", current.openai_endpoint) or ""
    ).strip().rstrip("/")
    same_openai_ep = openai_endpoint == current.openai_endpoint.rstrip("/")
    provider = str(payload.get("provider", current.provider) or "auto").strip().lower()
    if provider not in ("auto", "deepseek", "doubao", "openai_compat", "edge", "legacy", "local"):
        raise ValueError("无效的语音引擎模式")
    resource_id = str(
        payload.get("doubao_resource_id", current.doubao_resource_id) or ""
    ).strip()
    app_id = str(
        payload.get("doubao_app_id", current.doubao_app_id or "") or ""
    ).strip() or None

    raw_token = payload.get("doubao_access_token")
    if raw_token is None or str(raw_token).strip() == "__KEEP__":
        # Stored credentials belong only to the endpoint they were saved for.
        token = current.doubao_access_token if same_doubao_ep else None
    else:
        token = str(raw_token).strip() or None

    raw_api_key = payload.get("doubao_api_key")
    if raw_api_key is None or str(raw_api_key).strip() == "__KEEP__":
        api_key = current.doubao_api_key if same_doubao_ep else None
    else:
        api_key = str(raw_api_key).strip() or None

    raw_openai_key = payload.get("openai_api_key")
    if raw_openai_key is None or str(raw_openai_key).strip() == "__KEEP__":
        openai_key = current.openai_api_key if same_openai_ep else None
    else:
        openai_key = str(raw_openai_key).strip() or None

    return validate_tts_config(
        TtsConfig(
            provider=provider,  # type: ignore[arg-type]
            doubao_endpoint=doubao_endpoint,
            doubao_resource_id=resource_id,
            doubao_app_id=app_id,
            doubao_access_token=token,
            doubao_api_key=api_key,
            openai_endpoint=openai_endpoint,
            openai_model=str(payload.get("openai_model", current.openai_model) or "").strip(),
            openai_api_key=openai_key,
            voice_warm_friend=str(payload.get("voice_warm_friend", current.voice_warm_friend) or "").strip(),
            voice_tactical_coach=str(payload.get("voice_tactical_coach", current.voice_tactical_coach) or "").strip(),
            voice_banter_buddy=str(payload.get("voice_banter_buddy", current.voice_banter_buddy) or "").strip(),
            voice_concise_wiki=str(payload.get("voice_concise_wiki", current.voice_concise_wiki) or "").strip(),
        )
    )


def _tts_public_payload(cfg: TtsConfig, *, has_llm_key: bool | None = None) -> dict[str, Any]:
    if has_llm_key is None:
        has_llm_key = can_auto_deepseek(load_llm_config())
    return {
        "provider": cfg.provider,
        "doubao_endpoint": cfg.doubao_endpoint,
        "doubao_resource_id": cfg.doubao_resource_id,
        "doubao_app_id": cfg.doubao_app_id or "",
        "has_doubao_token": bool(cfg.doubao_access_token),
        "doubao_token_preview": _mask_key(cfg.doubao_access_token),
        "has_doubao_api_key": bool(cfg.doubao_api_key),
        "doubao_api_key_preview": _mask_key(cfg.doubao_api_key),
        "openai_endpoint": cfg.openai_endpoint,
        "openai_model": cfg.openai_model,
        "has_openai_api_key": bool(cfg.openai_api_key),
        "openai_api_key_preview": _mask_key(cfg.openai_api_key),
        "voice_warm_friend": cfg.voice_warm_friend,
        "voice_tactical_coach": cfg.voice_tactical_coach,
        "voice_banter_buddy": cfg.voice_banter_buddy,
        "voice_concise_wiki": cfg.voice_concise_wiki,
        "presets": TTS_PRESETS,
        "voice_options": VOICE_OPTIONS,
        **active_tts_engine_info(cfg, has_llm_key=has_llm_key),
    }


@web.middleware
async def _desktop_boundary(request, handler):
    desktop = request.path.startswith(("/api/v1/desktop/", "/app"))
    origin = request.headers.get("Origin")
    if origin and origin != f"{request.scheme}://{request.host}":
        raise web.HTTPForbidden(text="Cross-origin requests are disabled")
    if desktop:
        if request.remote not in {"127.0.0.1", "::1"} or request.rel_url.is_absolute() or request.url.host not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise web.HTTPForbidden()
        if request.method == "POST" and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        if (
            request.method == "POST"
            and request.path != "/api/v1/desktop/plugins/import"
            and request.content_length is not None
            and request.content_length > 2 * 1024 * 1024
        ):
            raise web.HTTPRequestEntityTooLarge(max_size=2 * 1024 * 1024, actual_size=request.content_length)
    response = await handler(request)
    if desktop:
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "media-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
    return response


def _mask_key(key: str | None) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "•" * len(key)
    return f"{key[:4]}••••{key[-4:]}"


def _pcm_to_wav(pcm: bytes, sample_rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _safe_load_community() -> list[dict[str, Any]]:
    path = ROOT / "assets" / "community.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items: list[dict[str, Any]] = []
    for row in raw:
        if isinstance(row, list) and len(row) >= 9:
            items.append(
                {
                    "id": str(row[0]),
                    "title": str(row[1]),
                    "category": str(row[2]),
                    "author": str(row[3]),
                    "summary": str(row[4]),
                    "rating": float(row[5]),
                    "downloads": str(row[6]),
                    "scene": str(row[7]),
                    "accent": str(row[8]),
                }
            )
    return items


def _daily_advice(persona_id: str, text: str) -> str:
    prefix = {
        "warm_friend": "慢慢来，",
        "tactical_coach": "行动重点：",
        "banter_buddy": "搭子支招：",
        "concise_wiki": "当前建议：",
    }.get(persona_id, "")
    clean = str(text or "").strip()
    if len(clean) > 84:
        clean = clean[:83] + "…"
    return prefix + clean


def _compute_collection_progress(
    pack: Any,
    *,
    contract: dict[str, Any],
    status_ext_key: str,
    live_frame: Any,
    is_connected: bool,
    is_replay: bool,
    chapter: int | None,
    ext: dict[str, Any],
) -> dict[str, Any]:
    """Compute trusted stage-scoped, category-grouped collection progress from loaded pack."""
    if is_replay:
        return {"state": "replay", "groups": []}
    if live_frame is None or not is_connected:
        return {"state": "offline", "groups": []}
    if type(chapter) is not int:
        return {"state": "unknown", "groups": []}
    raw_ids = ext.get("collected_item_ids")
    if not isinstance(raw_ids, list):
        return {"state": "unknown", "groups": []}
    complete_val = str(contract.get("complete_value") or "complete").strip()
    partial_prefix = str(contract.get("partial_prefix") or "unknown:").strip()
    group_map = contract.get("groups") if isinstance(contract.get("groups"), dict) else {}
    raw_status = ext.get(status_ext_key) if status_ext_key else None
    status = raw_status.strip() if isinstance(raw_status, str) else ""

    failed_kinds: set[str] = set()
    if status == complete_val:
        state = "complete"
    elif partial_prefix and status.startswith(partial_prefix):
        raw_failed = [s.strip() for s in status[len(partial_prefix):].split(",") if s.strip()]
        if not raw_failed or any(g not in group_map or not isinstance(group_map[g], list) for g in raw_failed):
            return {"state": "unknown", "groups": []}
        for g in raw_failed:
            for k in group_map[g]:
                if isinstance(k, str) and k.strip():
                    failed_kinds.add(k.strip())
        state = "partial"
    else:
        return {"state": "unknown", "groups": []}

    by_kind: dict[str, set[str]] = {}
    for poi in pack.pois:
        if poi.chapter is None or poi.chapter > chapter:
            continue
        pid = str(getattr(poi, "poi_id", "") or "").strip()
        kind = str(getattr(poi, "category", "") or "").strip()
        if not pid or not kind:
            continue
        by_kind.setdefault(kind, set()).add(pid)

    collected_set = {str(x).strip() for x in raw_ids if isinstance(x, str) and str(x).strip()}
    kind_labels = getattr(pack.config, "collectible_kind_labels", None) or {}
    configured_order = list(getattr(pack.config, "collectible_kinds", None) or [])
    ordered_kinds = [k for k in configured_order if k in by_kind]
    ordered_kinds.extend(k for k in by_kind if k not in ordered_kinds)

    groups: list[dict[str, Any]] = []
    done_total = 0
    eligible_total = 0
    for kind in ordered_kinds:
        eligible_ids = by_kind[kind]
        total = len(eligible_ids)
        if total <= 0:
            continue
        label = str(kind_labels.get(kind) or kind)
        eligible_total += total
        if kind in failed_kinds:
            groups.append({"label": label, "done": None, "total": total})
        else:
            done = len(eligible_ids & collected_set)
            done_total += done
            groups.append({"label": label, "done": done, "total": total})

    if state == "complete":
        return {
            "state": "complete",
            "done": done_total,
            "total": eligible_total,
            "groups": groups,
        }
    return {
        "state": "partial",
        "groups": groups,
    }


def _collection_counters(specs, ext):
    """Use adapter counters only when both parts of each pair are credible."""
    groups = []
    for spec in specs:
        if not isinstance(spec, dict):
            continue
        data = ext.get(spec.get("extension"))
        if not isinstance(data, dict):
            continue
        done, total = data.get(spec.get("done")), data.get(spec.get("total"))
        if type(done) is int and type(total) is int and 0 <= done <= total and total > 0:
            groups.append({"label": spec.get("label"), "done": done, "total": total})
    return groups


def _parse_int_range(value: Any, default: int, lo: int, hi: int) -> int:
    if type(value) is int:
        return max(lo, min(hi, value))
    return default


def _build_theme_preview(
    gid: str,
    manifest: dict[str, Any],
    ui_theme: dict[str, Any],
    desktop_meta: dict[str, Any],
    sample: dict[str, Any],
    accent_hex: str,
    dyn_accents: dict[str, str],
) -> dict[str, Any]:
    palette = ui_theme.get("palette") if isinstance(ui_theme.get("palette"), dict) else {}
    overlay_meta = ui_theme.get("overlay") if isinstance(ui_theme.get("overlay"), dict) else {}
    hud_meta = manifest.get("hud") if isinstance(manifest.get("hud"), dict) else {}
    flat_panel = bool(overlay_meta.get("flat_panel", False))
    raw_accent_labels = desktop_meta.get("accent_labels")
    accent_labels = {
        str(k).strip(): str(v).strip()
        for k, v in (raw_accent_labels.items() if isinstance(raw_accent_labels, dict) else ())
        if isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
    }
    sample_ext = (sample.get("extensions") or {}) if isinstance(sample, dict) else {}
    sample_hints = sample_ext.get("replay_hints") if isinstance(sample_ext.get("replay_hints"), dict) else {}
    tier_labels_raw = hud_meta.get("tier_labels") if isinstance(hud_meta.get("tier_labels"), dict) else {}
    return {
        "theme_id": str(ui_theme.get("theme_id") or gid),
        "display_name": str(ui_theme.get("display_name") or manifest.get("display_name") or gid),
        "style_preset": str(overlay_meta.get("style_preset") or ("flat_rail" if flat_panel else "default")),
        "flat_panel": flat_panel,
        "left_rail_px": _parse_int_range(overlay_meta.get("left_rail_px"), 0, 0, 12),
        "top_accent_bar_px": _parse_int_range(overlay_meta.get("top_accent_bar_px"), 0 if flat_panel else 2, 0, 8),
        "corner_radius_px": _parse_int_range(overlay_meta.get("corner_radius_px"), 0 if flat_panel else 4, 0, 20),
        "badge_radius_px": _parse_int_range(overlay_meta.get("badge_radius_px"), 0 if flat_panel else 3, 0, 12),
        "nav_radius_px": _parse_int_range(overlay_meta.get("nav_radius_px"), 0 if flat_panel else 4, 0, 12),
        "selection_bg": safe_css_color(palette.get("selection_bg")),
        "selection_fg": safe_css_color(palette.get("selection_fg")),
        "accent": accent_hex,
        "surface": safe_css_color(palette.get("surface")) or "rgba(26, 30, 38, 0.94)",
        "background": safe_css_color(palette.get("background")) or "rgba(16, 18, 24, 0.88)",
        "border": safe_css_color(palette.get("border")) or "#4B5565",
        "text_primary": safe_css_color(palette.get("text_primary")) or "#F1F3F6",
        "text_muted": safe_css_color(palette.get("text_muted")) or "#9AA4B2",
        "warning": safe_css_color(palette.get("warning")) or "#F2B84B",
        "danger": safe_css_color(palette.get("danger")) or "#EF5350",
        "safe": safe_css_color(palette.get("safe")) or "#4FC3F7",
        "dynamic_accents": dyn_accents,
        "accent_labels": accent_labels,
        "tier_labels": {
            "direction": str(tier_labels_raw.get("direction") or "L1 · 方向"),
            "approach": str(tier_labels_raw.get("approach") or "L2 · 思路"),
            "walkthrough": str(tier_labels_raw.get("walkthrough") or "L3 · 步骤"),
        },
        "sample_title": str(sample_hints.get("title") or desktop_meta.get("title") or gid),
        "sample_tiers": {
            "direction": str(sample_hints.get("direction") or desktop_meta.get("description") or "仅提示大方向与当前目标。"),
            "approach": str(sample_hints.get("approach") or "补充机制解法、弱点思路与风险避让。"),
            "walkthrough": str(sample_hints.get("walkthrough") or "给出清晰步骤与位置指引。"),
        },
    }


def _extract_wiki_shortcuts(desktop_meta: dict[str, Any]) -> list[dict[str, str]]:
    """Validate and pass through up to 3 read-only wiki shortcut pairs."""
    raw = desktop_meta.get("wiki_shortcuts")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        question = str(item.get("question") or "").strip()
        if not label or not question or len(label) > 24 or len(question) > 120:
            continue
        out.append({"label": label, "question": question})
        if len(out) >= 3:
            break
    return out


class _WikiHold(threading.Event):
    """Stop on physical release, page disconnect, or loss of the short UI lease."""

    def __init__(self, key):
        super().__init__()
        self.key = key
        self.renew()

    def renew(self):
        self.deadline = time.monotonic() + 0.75

    def is_set(self):
        if (time.monotonic() > self.deadline or sys.platform != "win32"
                or not ctypes.windll.user32.GetAsyncKeyState(self.key) & 0x8000):
            self.set()
        return super().is_set()


def attach_desktop_api(
    app: web.Application,
    *,
    state_hub: StateHub,
    agent: Any,
    games_dir: Path,
    started_mono: float,
    web_ui_dir: Path | None = None,
) -> None:
    """Attach Pudding-inspired desktop UI routes and static assets to aiohttp app."""

    ui_root = (web_ui_dir or (ROOT / "web_ui")).resolve()

    # Live HUD state cache updated by --hud-worker or desktop commands.
    hud_state: dict[str, Any] = {
        "hud_connected": False,
        "active_game_id": None,
        "always_on": True,
        "include_in_capture": False,
        "voice_enabled": True,
        "voice_state": "ready",
        "voice_stage": None,
        "collectibles_visible": False,
        "tour_active": False,
        "bindings": load_hotkey_bindings().model_dump(mode="json"),
        "hotkey_status": {},
        "hotkey_aliases": {},
        "last_voice_metrics": {},
        "updated_at": 0.0,
    }

    def hud_connected():
        return bool(
            hud_state["hud_connected"]
            and time.monotonic() - hud_state["updated_at"] < 5.0
        )

    def public_hud_state() -> dict[str, Any]:
        connected = hud_connected()
        out = {**hud_state, "hud_connected": connected}
        if not connected:
            out["voice_stage"] = None
            out["voice_state"] = "offline"
            out["hotkey_status"] = {}
        return out

    # Background-cached Windows process snapshot (never blocks request loop).
    proc_cache: dict[str, Any] = {"ts": 0.0, "games": set()}

    async def _get_running(catalog: dict[str, Any]) -> set[str]:
        now = time.monotonic()
        if now - proc_cache["ts"] > 2.5:
            found = await asyncio.to_thread(running_games, catalog)
            proc_cache["games"] = found
            proc_cache["ts"] = now
        return set(proc_cache["games"])

    def _build_games_payload(
        catalog: dict[str, Any],
        running_set: set[str],
        health: dict[str, Any],
        companion: CompanionConfig,
    ) -> list[dict[str, Any]]:
        connected_map = health.get("connected_games") or {}
        ordered_ids = sorted(
            catalog,
            key=lambda g: (
                (catalog[g].get("manifest") or {}).get("desktop", {}).get("order", 99),
                g,
            ),
        )
        result: list[dict[str, Any]] = []
        for gid in ordered_ids:
            entry = catalog[gid]
            manifest = entry.get("manifest") or {}
            desktop_meta = manifest.get("desktop") or {}
            ui_theme = entry.get("ui_theme") if isinstance(entry.get("ui_theme"), dict) else {}
            palette = ui_theme.get("palette") if isinstance(ui_theme.get("palette"), dict) else {}
            hud_opts = manifest.get("hud") if isinstance(manifest.get("hud"), dict) else {}
            folder = Path(entry.get("path") or (games_dir / gid))
            source_kind = str(entry.get("source_kind") or "builtin")
            cards, pois, chapters, sample = library(folder)
            conn_info = connected_map.get(gid) or {}
            live_frame = state_hub.latest_frames.get(gid)
            is_replay = bool(
                live_frame
                and live_frame.source
                and live_frame.source.adapter == "demo_replay"
            )
            is_connected = bool(conn_info.get("connected")) and not is_replay
            fresh = is_connected and fresh_frame(state_hub, gid) is not None
            frame_source = live_frame.model_dump(mode="json") if live_frame else sample

            region = (frame_source or {}).get("region") or {}
            chapter = region.get("chapter")
            if isinstance(chapter, str) and chapter.isdecimal():
                chapter = int(chapter)
            if type(chapter) is not int:
                chapter = None
            zone_name = region.get("zone_name") or region.get("zone_id") or "待机预览"
            objective = ((frame_source or {}).get("objective") or {}).get(
                "current_text"
            ) or ""
            ext = (frame_source or {}).get("extensions") or {}
            replay_hints = ext.get("replay_hints") or {}

            collected_count: int | None = None
            eligible_count: int | None = None
            collection_info: dict[str, Any] | None = None
            coll_contract = desktop_meta.get("collection_progress")
            status_ext_key = str((manifest.get("hud") or {}).get("collection_status_extension") or "")
            try:
                pack = agent.knowledge_engine.load_pack(gid)
                if not live_frame or not region.get("zone_name"):
                    zone_name = (
                        resolve_zone_display_name(
                            region.get("zone_id"),
                            pack.config.zone_names,
                            pack.config.zone_group_divisor,
                        )
                        or zone_name
                    )
                if isinstance(coll_contract, dict) and coll_contract.get("identity") == "poi_id":
                    collection_info = _compute_collection_progress(
                        pack,
                        contract=coll_contract,
                        status_ext_key=status_ext_key,
                        live_frame=live_frame,
                        is_connected=fresh,
                        is_replay=is_replay,
                        chapter=chapter,
                        ext=ext,
                    )
                    if collection_info.get("state") == "complete":
                        collected_count = collection_info.get("done")
                        eligible_count = collection_info.get("total")
                elif fresh and chapter is not None and isinstance(
                    ext.get("collected_item_ids"), list
                ):
                    eligible = [
                        p
                        for p in pack.pois
                        if p.chapter is not None and p.chapter <= chapter and p.item_ids
                    ]
                    if eligible:
                        done = completed_item_ids(
                            live_frame, eligible, pack.config.zone_group_divisor
                        )
                        collected_count = sum(
                            any(str(i) in done for i in p.item_ids) for p in eligible
                        )
                        eligible_count = len(eligible)
            except Exception:
                pass

            required_files = (manifest.get("diagnostics") or {}).get("required_files")
            has_loader_checks = isinstance(required_files, dict) and any(
                bool(v) for v in required_files.values()
            )

            cover_rel = None
            for ext_name in (".jpg", ".png", ".webp"):
                candidate = ui_root / "assets" / f"cover_{gid}{ext_name}"
                if candidate.is_file():
                    cover_rel = f"/app/assets/cover_{gid}{ext_name}"
                    break

            raw_advice = (
                replay_hints.get("direction")
                or objective
                or desktop_meta.get("description")
                or manifest.get("engine")
                or ""
            )

            caps = manifest.get("capabilities") or {}
            if live_frame and live_frame.capabilities:
                caps = live_frame.capabilities.model_dump(mode="json")

            vitals = (frame_source or {}).get("vitals") or {}
            position = ((frame_source or {}).get("pose") or {}).get("position")

            progress_payload: dict[str, Any] = {
                "chapter": chapter,
                "zone_name": zone_name,
                "objective": objective,
                "collected": collected_count,
                "eligible": eligible_count,
                "chapter_pct": (
                    round(
                        100
                        * sum(x <= chapter for x in chapters)
                        / len(chapters)
                    )
                    if isinstance(chapter, int) and chapters
                    else None
                ),
            }
            counters = desktop_meta.get("collection_counters")
            if isinstance(counters, list) and counters:
                groups = _collection_counters(counters, ext) if fresh else []
                progress_payload["counters"] = groups
                if len(groups) == len(counters):
                    progress_payload["collected"] = sum(g["done"] for g in groups)
                    progress_payload["eligible"] = sum(g["total"] for g in groups)
            if collection_info is not None:
                progress_payload["collection"] = collection_info

            dyn_css_map = safe_dynamic_css_map(palette)
            status_obj: dict[str, Any] | None = None
            live_status_payload: dict[str, Any] | None = None
            if live_frame is not None and is_connected:
                live_exts = live_frame.extensions or {}
                status_obj = read_hud_status(hud_opts, live_exts, dyn_css_map.keys())
                web_chips = serialize_chips_for_web(status_obj["chips"], dyn_css_map)
                if status_obj["line"] or web_chips:
                    live_status_payload = {
                        "line": status_obj["line"],
                        "chips": web_chips,
                    }
            css_theme = build_css_theme(palette, status_obj)
            static_accent = safe_css_color(palette.get("accent")) or "#FA7924"
            theme_preview = _build_theme_preview(
                gid,
                manifest,
                ui_theme,
                desktop_meta,
                sample,
                static_accent,
                dyn_css_map,
            )

            wiki_stage = chapter if fresh and chapter is not None else chapters[0]
            pool = stage_questions(sample, wiki_stage)
            tips = stage_tips(sample, wiki_stage)
            if not pool:
                pool = [str(tip["terms"][0]) for tip in tips if tip.get("terms")]
            for question in ("当前阶段我该优先做什么？", "这里有哪些容易忽略的细节？", "有什么节省资源的技巧？",
                             "出发前需要准备什么？", "哪些操作适合先练习？"):
                if len(pool) >= max(3, len(sample.get("desktop_questions") or [])):
                    break
                if question not in pool:
                    pool.append(question)

            is_running = gid in running_set
            expects_mod = (
                source_kind != "community"
                and str(manifest.get("adapter_type") or "") != "screen_only_pack"
                and any(
                    bool(caps.get(k))
                    for k in ("position", "vitals", "objective", "region", "entities")
                )
            )
            if is_connected:
                telemetry_health = {
                    "state": "connected",
                    "label": "实机遥测正常",
                    "fallback_hint": "",
                }
            elif is_running and expects_mod:
                telemetry_health = {
                    "state": "mod_fallback",
                    "label": "Mod 遥测离线 · 已优雅降级",
                    "fallback_hint": (
                        "检测到游戏正在运行，但暂未收到实时遥测（可能是未装 Mod 或游戏版本更新导致插件暂时失效）。"
                        "已自动保持纯画面语音看图与随行百科陪伴，不影响正常游玩；可点「让 AI 帮我装」一键排查修复。"
                    ),
                }
            elif not expects_mod:
                telemetry_health = {
                    "state": "screen_only",
                    "label": "纯画面零 Mod 模式",
                    "fallback_hint": "无需游戏内 Mod：支持随行百科、本地三层防剧透指引与 F1 语音按需看图。",
                }
            else:
                telemetry_health = {
                    "state": "standby",
                    "label": "等待游戏启动",
                    "fallback_hint": "",
                }

            result.append(
                {
                    "game_id": gid,
                    "source_kind": source_kind,
                    "title": desktop_meta.get("title")
                    or str(manifest.get("display_name") or gid).split("(")[0].strip(),
                    "display_name": manifest.get("display_name") or gid,
                    "description": desktop_meta.get("description")
                    or manifest.get("notes")
                    or "",
                    "engine": manifest.get("engine") or "",
                    "adapter_type": manifest.get("adapter_type") or "",
                    "accent": static_accent,
                    "theme": css_theme,
                    "live_status": live_status_payload,
                    "theme_preview": theme_preview,
                    "scene": desktop_meta.get("scene") or "forest",
                    "cover_url": cover_rel,
                    "cover_focus": _parse_int_range(desktop_meta.get("cover_focus"), 50, 0, 100),
                    "cards_count": len(cards),
                    "pois_count": len(pois),
                    "chapters": chapters,
                    "has_frame": live_frame is not None and not is_replay,
                    "is_replay": is_replay,
                    "has_loader_checks": has_loader_checks,
                    "wiki_shortcuts": _extract_wiki_shortcuts(desktop_meta),
                    "wiki_tips": [
                        {
                            "terms": tip.get("terms") or [],
                            "question": (tip.get("terms") or [""])[0],
                        }
                        for tip in tips
                    ],
                    "wiki_stage": wiki_stage,
                    "quick_questions": pool[:3],
                    "question_pool": pool,
                    "running": is_running,
                    "connected": is_connected,
                    "telemetry_health": telemetry_health,
                    "hz": float(conn_info.get("hz") or 0.0) if is_connected else 0.0,
                    "last_seen_age_sec": conn_info.get("last_seen_age_sec"),
                    "capabilities": caps,
                    "progress": progress_payload,
                    "daily_advice": _daily_advice(companion.persona_id, raw_advice),
                    "telemetry_summary": {
                        "hp": vitals.get("health"),
                        "max_hp": vitals.get("max_health"),
                        "weapon": ext.get("current_weapon"),
                        "position": position,
                        "mode": ((frame_source or {}).get("session") or {}).get("mode"),
                    },
                }
            )
        return result

    async def handle_bootstrap(_request: web.Request) -> web.Response:
        catalog = discover_manifests(games_dir)
        running_set = await _get_running(catalog)
        health = {
            **state_hub.health_snapshot(),
            "uptime_sec": int(time.monotonic() - started_mono),
        }
        companion = CompanionConfig.load()
        voice = VoiceSettings.load()
        llm_cfg = load_llm_config()
        tts_cfg = load_tts_config()
        games_list = _build_games_payload(catalog, running_set, health, companion)

        if hud_state.get("active_game_id") not in catalog:
            active = health.get("active_game_id")
            hud_state["active_game_id"] = active if active in catalog else default_game_id(catalog)

        personas_list = [
            {
                "id": pid,
                "name": meta[0],
                "default_nick": meta[1],
                "tag": meta[2],
                "greeting": meta[3],
                "style_desc": meta[4],
                "avatar_url": next((
                    f"/app/assets/personas/{pid}.{ext}" for ext in ("webp", "png", "jpg")
                    if (ui_root / "assets" / "personas" / f"{pid}.{ext}").is_file()
                ), None),
            }
            for pid, meta in PERSONAS.items()
        ]
        modes_list = [{"id": mid, "label": mlabel} for mid, mlabel in MODES.items()]

        return web.json_response(
            {
                "games": games_list,
                "companion": companion.model_dump(mode="json"),
                "personas": personas_list,
                "spoiler_modes": modes_list,
                "voice_settings": voice.model_dump(mode="json"),
                "tts": _tts_public_payload(tts_cfg),
                "llm": {
                    "has_api_key": bool(llm_cfg.api_key),
                    "api_key_preview": _mask_key(llm_cfg.api_key),
                    "base_url": llm_cfg.base_url,
                    "model": llm_cfg.model,
                    "reasoning_effort": llm_cfg.reasoning_effort or "off",
                    "is_configured": agent.llm_client.is_configured,
                    "presets": PROVIDER_PRESETS,
                },
                "hud": public_hud_state(),
                "health": health,
                "community": _safe_load_community(),
                "feedback": recent_feedback(),
                "github_issues_url": GITHUB_ISSUES_URL,
                "has_mascot": (ui_root / "assets" / "mascot.png").is_file(),
            }
        )

    async def handle_status(_request: web.Request) -> web.Response:
        catalog = discover_manifests(games_dir)
        running_set = await _get_running(catalog)
        health = {
            **state_hub.health_snapshot(),
            "uptime_sec": int(time.monotonic() - started_mono),
        }
        return web.json_response(
            {
                "running_games": sorted(running_set),
                "games": _build_games_payload(
                    catalog, running_set, health, CompanionConfig.load()
                ),
                "health": health,
                "hud": public_hud_state(),
            }
        )

    async def handle_hud_state(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        if payload.get("active_game_id") is not None and str(
            payload["active_game_id"]
        ) not in discover_manifests(games_dir):
            return web.json_response({"error": "unknown_game"}, status=400)
        if "voice_stage" in payload and payload["voice_stage"] not in (
            None,
            "opening",
            "listening",
            "thinking",
            "playing",
        ):
            payload = {**payload, "voice_stage": None}
        if "hotkey_status" in payload and not isinstance(payload["hotkey_status"], dict):
            payload = {**payload, "hotkey_status": {}}
        if "hotkey_aliases" in payload and not isinstance(payload["hotkey_aliases"], dict):
            payload = {**payload, "hotkey_aliases": {}}
        hud_state.update({k: v for k, v in payload.items() if k in hud_state})
        hud_state["hud_connected"] = True
        hud_state["updated_at"] = time.monotonic()
        if preview_task and hud_speaking():
            preview_task.cancel()
        await state_hub.publish_desktop_event("desktop_hud_state", dict(hud_state))
        return web.json_response({"ok": True})

    async def handle_command(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict) or not payload.get("action"):
            return web.json_response({"error": "missing_action"}, status=400)

        action = str(payload["action"])
        if action == "open_plugin_folder":
            gid = str(payload.get("game_id") or "")
            catalog = discover_manifests(games_dir)
            if gid not in catalog:
                return web.json_response({"error": "unknown_game"}, status=404)
            target = Path(catalog[gid].get("path") or (games_dir / gid)).resolve()
            if sys.platform == "win32" and target.is_dir():
                os.startfile(str(target))
            return web.json_response({"ok": True, "path": str(target)})

        if action == "open_external":
            url = str(payload.get("url") or "")
            if url != GITHUB_ISSUES_URL:
                return web.json_response({"error": "invalid_url"}, status=400)
            if sys.platform == "win32":
                os.startfile(url)
            else:
                subprocess.Popen(["xdg-open", url])
            return web.json_response({"ok": True})

        if action not in {
            "select_game",
            "set_always_on",
            "set_capture",
            "set_voice_enabled",
            "toggle_tour",
            "trigger_hotkey",
            "open_hotkey_settings",
            "shutdown",
        }:
            return web.json_response({"error": "unknown_command"}, status=400)
        if action == "trigger_hotkey" and payload.get("key") not in (
            "progressive_guide",
            "toggle_collectibles",
        ):
            return web.json_response({"error": "unknown_hotkey"}, status=400)
        if action == "select_game" and str(
            payload.get("game_id")
        ) not in discover_manifests(games_dir):
            return web.json_response({"error": "unknown_game"}, status=400)
        if "value" in payload and not isinstance(payload["value"], bool):
            return web.json_response({"error": "invalid_switch"}, status=400)
        # Only the worker heartbeat confirms an actual HUD change.
        if not hud_connected() and action not in ("select_game", "shutdown"):
            return web.json_response({"error": "悬浮窗尚未连接"}, status=503)
        if action == "select_game" and not hud_connected():
            hud_state["active_game_id"] = str(payload["game_id"])
        await state_hub.publish_desktop_event("desktop_command", payload)
        return web.json_response(
            {"ok": True, "hud": public_hud_state()}
        )

    async def handle_save_companion(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        current = CompanionConfig.load().model_dump()
        current.update({k: v for k, v in payload.items() if k in current})
        try:
            updated = CompanionConfig.model_validate(current)
            updated.save()
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(
            {"ok": True, "companion": updated.model_dump(mode="json")}
        )

    async def handle_save_voice(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        current = VoiceSettings.load().model_dump()
        current.update({k: v for k, v in payload.items() if k in current})
        try:
            updated = VoiceSettings.model_validate(current)
            updated.save()
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        await state_hub.publish_desktop_event(
            "desktop_command", {"action": "reload_voice_settings"}
        )
        return web.json_response(
            {"ok": True, "voice_settings": updated.model_dump(mode="json")}
        )

    def hud_speaking():
        return hud_connected() and (hud_state["voice_stage"] or
            hud_state["voice_state"] in ("opening", "listening", "thinking", "playing"))

    async def handle_dictation(request):
        # Control and transcript only. No browser audio, no game screenshots or HUD commands.
        if request.headers.get("Origin") != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden()
        from core.voice_audio import RecognitionModelError, record

        ws = web.WebSocketResponse(max_msg_size=256)
        await ws.prepare(request)
        game = discover_manifests(games_dir).get(request.query.get("game"))
        key = {"mouse": 1, "space": 32}.get(request.query.get("key"))
        if not game or not key or hud_speaking() or not hud_state["voice_enabled"] or dictation.turn_lock.locked():
            await ws.send_json({"error": "语音已关闭或正在使用，请稍后重试"})
            await ws.close()
            return ws

        async with dictation.turn_lock:
            hold = _WikiHold(key)
            job = None
            try:
                if await ws.receive_str(timeout=2) != "hold" or hold.is_set():
                    await ws.send_json({"error": "请持续按住，等待麦克风就绪"})
                    return ws
                dictation.configure_vocabulary(game["manifest"].get("voice_vocabulary"))
                loop = asyncio.get_running_loop()
                ready = asyncio.Event()
                job = loop.run_in_executor(dictation.worker, record, hold,
                                           lambda _: loop.call_soon_threadsafe(ready.set), dictation)
                announced = False
                while not job.done():
                    if hud_speaking() or not hud_state["voice_enabled"]:
                        hold.set()
                        await ws.send_json({"error": "游戏语音已接管，已停止听写"})
                        return ws
                    if ready.is_set() and not announced:
                        await ws.send_json({"listening": True})
                        announced = True
                    msg = await ws.receive(timeout=1)
                    if msg.type != web.WSMsgType.TEXT or msg.data not in ("hold", "release"):
                        return ws
                    if msg.data == "release":
                        hold.set()
                        break
                    hold.renew()
                text = await asyncio.wait_for(asyncio.shield(job), timeout=10)
                await ws.send_json({"text": text} if text else {"error": "没听清，请按住再说一次"})
            except (FileNotFoundError, ImportError, RecognitionModelError):
                await ws.send_json({"error": "缺少离线语音模型或组件，请检查设置中的自检结果"})
            except TimeoutError:
                await ws.send_json({"error": "听写超时，请松开后重试"})
            except (ConnectionError, TypeError):
                pass
            except Exception:
                await ws.send_json({"error": "听写失败，请检查本地模型、麦克风和录音权限"})
            finally:
                hold.set()
                if job is not None:
                    await asyncio.gather(job, return_exceptions=True)
                await ws.close()
        return ws

    from core.voice_audio import VoiceAudio
    dictation = VoiceAudio()

    async def close_dictation(_app):
        await asyncio.to_thread(dictation.close)

    app.on_cleanup.append(close_dictation)

    preview_lock = asyncio.Lock()
    preview_task = None

    async def handle_speak(request: web.Request) -> web.Response:
        nonlocal preview_task
        if preview_lock.locked() or hud_speaking() or dictation.turn_lock.locked():
            return web.json_response({"error": "语音正在使用，请稍后再试"}, status=409)
        async with preview_lock:
            preview_task = asyncio.create_task(synthesize_preview(request))
            try:
                return await preview_task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                return web.json_response({"error": "已暂停试听"}, status=409)
            finally:
                preview_task = None

    async def synthesize_preview(request):
        if hud_speaking() or dictation.turn_lock.locked():
            return web.json_response({"error": "语音正在使用，请稍后再试"}, status=409)
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        text = str(payload.get("text") or "").strip()[:220]
        if not text:
            return web.json_response({"error": "empty_text"}, status=400)
        voice_id = str(payload.get("voice_id") or VoiceSettings.load().voice_id)
        if voice_id not in (
            "auto",
            "warm_friend",
            "tactical_coach",
            "banter_buddy",
            "concise_wiki",
            "stella",
            "tide",
            "local",
        ):
            voice_id = "auto"
        raw_persona = payload.get("persona_id")
        persona_id = raw_persona if isinstance(raw_persona, str) and raw_persona in PERSONAS else None
        chunks: list[bytes] = []
        try:
            from contextlib import aclosing
            async with asyncio.timeout(40), aclosing(
                agent.llm_client.synthesize(text, voice_id, persona_id=persona_id)
            ) as stream:
                size = 0
                async for chunk in stream:
                    if hud_speaking() or dictation.turn_lock.locked():
                        return web.json_response({"error": "已暂停试听"}, status=409)
                    size += len(chunk)
                    if size > 48000 * 60:
                        return web.json_response({"error": "朗读内容过长"}, status=413)
                    chunks.append(chunk)
        except TimeoutError:
            return web.json_response({"error": "语音合成超时，请稍后重试"}, status=503)
        except Exception:
            return web.json_response({"error": "语音合成失败，请检查语音服务或切换本地语音"}, status=503)
        pcm = b"".join(chunks)
        if not pcm:
            return web.json_response({"error": "未生成有效音频"}, status=503)
        return web.Response(body=_pcm_to_wav(pcm, 24000), content_type="audio/wav")

    async def handle_save_llm(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        try:
            cfg = _requested_config(payload)
            save_llm_config(cfg)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(
            {
                "ok": True,
                "llm": {
                    "has_api_key": bool(cfg.api_key),
                    "api_key_preview": _mask_key(cfg.api_key),
                    "base_url": cfg.base_url,
                    "model": cfg.model,
                    "reasoning_effort": cfg.reasoning_effort or "off",
                    "is_configured": agent.llm_client.is_configured,
                },
            }
        )

    async def handle_test_llm(request: web.Request) -> web.Response:
        try:
            cfg = _requested_config(await request.json())
        except web.HTTPException:
            raise
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        ok, latency_ms, message = await test_connection(cfg)
        return web.json_response(
            {"ok": ok, "latency_ms": latency_ms, "message": message}
        )

    async def handle_save_tts(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        try:
            cfg = _requested_tts_config(payload)
            save_tts_config(cfg)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        await state_hub.publish_desktop_event(
            "desktop_command", {"action": "reload_voice_settings"}
        )
        return web.json_response({"ok": True, "tts": _tts_public_payload(cfg)})

    async def handle_test_tts(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        try:
            cfg = _requested_tts_config(payload)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        raw_persona = payload.get("persona_id") if isinstance(payload, dict) else None
        persona_id = raw_persona if isinstance(raw_persona, str) and raw_persona in PERSONAS else "warm_friend"
        ok, latency_ms, message = await test_tts_connection(cfg, persona_id=persona_id)
        return web.json_response(
            {"ok": ok, "latency_ms": latency_ms, "message": message}
        )

    async def catalog_changed(gid):
        agent.knowledge_engine.invalidate_pack(gid)
        clear_wiki_caches()
        state_hub.forget_game(gid)
        proc_cache["ts"] = 0.0
        catalog = discover_manifests(games_dir)
        if hud_state.get("active_game_id") not in catalog:
            hud_state["active_game_id"] = default_game_id(catalog)
        await state_hub.publish_desktop_event(
            "desktop_command", {"action": "reload_catalog", "game_id": gid}
        )

    async def handle_import_plugin(request: web.Request) -> web.Response:
        limit = 36 * 1024 * 1024
        if (request.content_length or 0) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=request.content_length)
        body = bytearray()
        async for chunk in request.content.iter_chunked(64 * 1024):
            size = len(body) + len(chunk)
            if size > limit:
                raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=size)
            body.extend(chunk)
        try:
            payload = json.loads(body)
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        raw_b64 = payload.get("data_base64")
        if not isinstance(raw_b64, str) or not raw_b64.strip():
            return web.json_response({"error": "缺少压缩包数据 (data_base64)"}, status=400)
        # Base64 expands bytes by ~4/3; reject oversized uploads before decoding.
        if len(raw_b64) > int(MAX_ZIP_BYTES * 1.4):
            return web.json_response({"error": "插件包过大（上限 25 MB）"}, status=413)
        try:
            raw_bytes = base64.b64decode(raw_b64.strip(), validate=True)
        except Exception:
            return web.json_response({"error": "压缩包编码无效"}, status=400)
        try:
            info = await asyncio.to_thread(
                install_tier1_zip, raw_bytes, builtin_games_dir=games_dir
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"error": f"导入失败：{exc}"}, status=500)
        await catalog_changed(info["game_id"])
        return web.json_response({"ok": True, "plugin": info})

    async def handle_remove_plugin(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        gid = str(payload.get("game_id") or "").strip()
        try:
            removed = await asyncio.to_thread(remove_tier1_plugin, gid)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if not removed:
            return web.json_response({"error": "未找到该社区插件（内置插件不可卸载）"}, status=404)
        await catalog_changed(gid)
        return web.json_response({"ok": True, "game_id": gid})

    async def handle_agent_setup(request: web.Request) -> web.Response:
        gid = str(request.query.get("game_id") or "").strip()
        catalog = discover_manifests(games_dir)
        if gid and gid not in catalog:
            return web.json_response({"error": "unknown_game"}, status=404)

        skills_root = ROOT / "skills"
        skill_id = "setup-yinluren"
        game_title = "引路人本体"
        untrusted_readme = ""
        entry = catalog.get(gid) if gid else None
        if entry and entry.get("source_kind") == "builtin":
            manifest = entry.get("manifest") or {}
            game_title = (manifest.get("desktop") or {}).get("title") or manifest.get("display_name") or gid
            slug = gid.replace("_", "-")
            candidate = skills_root / f"setup-{slug}" / "SKILL.md"
            if re.fullmatch(r"[a-zA-Z0-9-]+", slug) and candidate.is_file():
                skill_id = f"setup-{slug}"
        elif entry:
            game_title = "社区游戏插件"
            readme = Path(entry["path"]) / "README.md"
            if readme.is_file() and not readme.is_symlink():
                with readme.open("rb") as source:
                    untrusted_readme = source.read(64 * 1024).decode("utf-8", errors="replace")
        skill_path = skills_root / skill_id / "SKILL.md"
        if not skill_path.resolve().is_relative_to(skills_root.resolve()):
            raise web.HTTPForbidden()

        skill_body = (
            skill_path.read_text(encoding="utf-8")
            if skill_path is not None and skill_path.is_file()
            else "请引导用户检查引路人根目录 .env、离线中文语音识别模型与对应游戏插件配置。"
        )
        llm_cfg = load_llm_config()
        tts_cfg = load_tts_config()
        tts_info = active_tts_engine_info(tts_cfg, has_llm_key=can_auto_deepseek(llm_cfg))
        voice_dir = RUNTIME / "voice"
        asr_ready = all(
            (voice_dir / f).is_file()
            for f in ("encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx", "tokens.txt")
        )
        running_set = await _get_running(catalog)
        health = state_hub.health_snapshot()
        connected_games = health.get("connected_games") or {}
        conn_flag = bool((connected_games.get(gid) or {}).get("connected")) if gid else False

        env_lines = [
            f"- 目标对象：{game_title}" + (f" ({gid})" if re.fullmatch(r"[a-zA-Z0-9_-]+", gid) else ""),
            f"- AI 大模型：{'已配置' if agent.llm_client.is_configured else '纯本地模式'}",
            f"- 语音合成引擎：{tts_info['active_engine']}",
            f"- 离线中文 ASR：{'已就绪' if asr_ready else '未检测到完整模型'}",
        ]
        if gid:
            env_lines.append(
                f"- 游戏状态：{'运行中' if gid in running_set else '未运行'} / {'遥测已连' if conn_flag else '遥测未连接'}"
            )

        prompt_text = (
            f"请你作为我的本机配置助手，帮我完成「引路人」的【{game_title}】初始化配置与联调。\n"
            "请先探测环境，写入任何游戏目录前先列出精确目标路径征得我确认，严禁触碰存档或泄露密钥。\n\n"
            "## 当前本机环境摘要（已脱敏）\n"
            + "\n".join(env_lines)
            + "\n\n## 请严格按以下 Skill 步骤执行\n\n"
            + skill_body.strip()
            + "\n"
        )
        secrets = (llm_cfg.api_key, tts_cfg.doubao_access_token, tts_cfg.doubao_api_key,
                   tts_cfg.openai_api_key, tts_cfg.doubao_app_id)

        def redact(value):
            if not value:
                return value
            for secret in sorted(filter(None, secrets), key=len, reverse=True):
                value = value.replace(secret, "[已脱敏]")
            value = re.sub(r"(?i)\bsk-[\w-]{8,}", "[已脱敏]", value)
            return re.sub(r"(?im)(\b[\w-]*(?:api[_-]?key|token|secret|authorization)[\x22']?\s*[:=]\s*).+$",
                          r"\1[已脱敏]", value)

        fields = {
            "game_id": gid or None,
            "game_title": game_title,
            "skill_id": skill_id,
            "skill_path": skill_path.relative_to(ROOT).as_posix(),
            "prompt_text": prompt_text,
            "untrusted_readme": untrusted_readme,
        }
        return web.json_response({"ok": True, **{k: redact(v) for k, v in fields.items()}})

    async def handle_post_feedback(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except web.HTTPException:
            raise
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        category = str(payload.get("category") or "功能建议")
        game_id = str(
            payload.get("game_id") or hud_state.get("active_game_id") or "general"
        )
        content = str(payload.get("content") or "")
        try:
            record_feedback(category, game_id, content)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, "feedback": recent_feedback()})

    async def handle_self_check(_request: web.Request) -> web.Response:
        catalog = discover_manifests(games_dir)
        running_set = await _get_running(catalog)
        voice_dir = RUNTIME / "voice"
        asr_ready = all(
            (voice_dir / f).is_file()
            for f in (
                "encoder.int8.onnx",
                "decoder.onnx",
                "joiner.int8.onnx",
                "tokens.txt",
            )
        )
        llm_cfg = load_llm_config()
        tts_info = active_tts_engine_info(load_tts_config(), has_llm_key=can_auto_deepseek(llm_cfg))
        checks = [
            {
                "name": "本地统一网关 (127.0.0.1:17890)",
                "ok": True,
                "detail": f"运行中 · 已在线 {int(time.monotonic() - started_mono)}s",
            },
            {
                "name": "游戏插件与防剧透知识库",
                "ok": len(catalog) > 0,
                "detail": f"已加载 {len(catalog)} 款游戏插件",
            },
            {
                "name": "本地离线中文语音识别 (sherpa-onnx)",
                "ok": asr_ready,
                "detail": "模型完整就绪" if asr_ready else "未检测到离线模型文件",
            },
            {
                "name": "语音合成引擎 (TTS)",
                "ok": tts_info["active_engine"] in ("doubao", "openai_compat", "deepseek", "edge"),
                "detail": tts_info["label"],
            },
            {
                "name": "AI 大模型接口配置",
                "ok": bool(agent.llm_client.is_configured),
                "detail": (
                    f"{llm_cfg.model} 已配置"
                    if agent.llm_client.is_configured
                    else "未配 API Key（本地 0ms 知识库与离线语音仍可用）"
                ),
            },
            {
                "name": "透明穿透 HUD 悬浮进程",
                "ok": hud_connected(),
                "detail": (
                    "已连接并同步主题"
                    if hud_connected()
                    else "浏览器预览模式（未附着桌面 HUD）"
                ),
            },
            {
                "name": "本机已运行游戏检测",
                "ok": True,
                "detail": (
                    "检测到运行中：" + ", ".join(sorted(running_set))
                    if running_set
                    else "当前未检测到已适配游戏启动"
                ),
            },
        ]
        return web.json_response(
            {"ok": all(c["ok"] for c in checks[:2]), "checks": checks}
        )

    async def handle_app_index(_request: web.Request) -> web.StreamResponse:
        index_file = ui_root / "index.html"
        if not index_file.is_file():
            return web.Response(text="web_ui/index.html not found", status=404)
        return web.FileResponse(index_file, headers={"Cache-Control": "no-store"})

    async def handle_app_asset(request: web.Request) -> web.StreamResponse:
        rel = request.match_info.get("path", "").lstrip("/")
        if not rel:
            return await handle_app_index(request)
        target = (ui_root / rel).resolve()
        try:
            target.relative_to(ui_root)
        except ValueError:
            return web.Response(text="forbidden", status=403)
        if not target.is_file():
            return web.Response(text="not found", status=404)
        headers = (
            {"Cache-Control": "no-store"}
            if target.suffix in (".html", ".js", ".css")
            else {}
        )
        return web.FileResponse(target, headers=headers)

    app.middlewares.append(_desktop_boundary)
    app.add_routes(
        [
            web.get("/app", handle_app_index),
            web.get("/app/", handle_app_index),
            web.get("/app/{path:.*}", handle_app_asset),
            web.get("/api/v1/desktop/bootstrap", handle_bootstrap),
            web.get("/api/v1/desktop/status", handle_status),
            web.post("/api/v1/desktop/hud-state", handle_hud_state),
            web.post("/api/v1/desktop/command", handle_command),
            web.post("/api/v1/desktop/companion", handle_save_companion),
            web.post("/api/v1/desktop/voice", handle_save_voice),
            web.get("/api/v1/desktop/dictation", handle_dictation),
            web.post("/api/v1/desktop/speak", handle_speak),
            web.post("/api/v1/desktop/llm", handle_save_llm),
            web.post("/api/v1/desktop/llm/test", handle_test_llm),
            web.post("/api/v1/desktop/tts", handle_save_tts),
            web.post("/api/v1/desktop/tts/test", handle_test_tts),
            web.post("/api/v1/desktop/plugins/import", handle_import_plugin),
            web.post("/api/v1/desktop/plugins/remove", handle_remove_plugin),
            web.get("/api/v1/desktop/agent-setup", handle_agent_setup),
            web.post("/api/v1/desktop/feedback", handle_post_feedback),
            web.post("/api/v1/desktop/self-check", handle_self_check),
        ]
    )
