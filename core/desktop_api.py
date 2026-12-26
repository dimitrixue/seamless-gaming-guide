"""Desktop UI REST API, WebSocket bridge, and static WebView2 frontend routes."""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Any

from aiohttp import web

from core.adapter_base import discover_manifests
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
from core.poi_matcher import completed_item_ids, resolve_zone_display_name
from core.process_watch import running_games
from core.runtime_paths import ROOT, RUNTIME
from core.state_hub import StateHub
from core.voice import VoiceSettings
from core.wiki import library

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
        "note": "标准 OpenAI 兼容接口",
    },
    {
        "id": "gemini",
        "name": "Gemini (OpenAI 兼容)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "note": "支持图文多模态",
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


@web.middleware
async def _desktop_boundary(request, handler):
    desktop = request.path.startswith(("/api/v1/desktop/", "/app"))
    origin = request.headers.get("Origin")
    if origin and origin != f"{request.scheme}://{request.host}":
        raise web.HTTPForbidden(text="Cross-origin requests are disabled")
    if desktop:
        if request.rel_url.is_absolute() or request.url.host not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise web.HTTPForbidden()
        if request.method == "POST" and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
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
            folder = games_dir / gid
            cards, pois, chapters, sample = library(folder)
            conn_info = connected_map.get(gid) or {}
            live_frame = state_hub.latest_frames.get(gid)
            is_replay = bool(
                live_frame
                and live_frame.source
                and live_frame.source.adapter == "demo_replay"
            )
            is_connected = bool(conn_info.get("connected")) and not is_replay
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
                        is_connected=is_connected,
                        is_replay=is_replay,
                        chapter=chapter,
                        ext=ext,
                    )
                    if collection_info.get("state") == "complete":
                        collected_count = collection_info.get("done")
                        eligible_count = collection_info.get("total")
                elif chapter is not None and isinstance(
                    ext.get("collected_item_ids"), list
                ):
                    eligible = [
                        p
                        for p in pack.pois
                        if p.chapter is not None and p.chapter <= chapter and p.item_ids
                    ]
                    if eligible and live_frame is not None:
                        done = completed_item_ids(
                            live_frame, eligible, pack.config.zone_group_divisor
                        )
                        collected_count = sum(
                            any(str(i) in done for i in p.item_ids) for p in eligible
                        )
                        eligible_count = len(eligible)
                    elif eligible:
                        done_set = {str(x) for x in ext.get("collected_item_ids") or []}
                        collected_count = sum(
                            any(str(i) in done_set for i in p.item_ids)
                            for p in eligible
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

            result.append(
                {
                    "game_id": gid,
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
                        for tip in (sample.get("wiki_tips") or [])
                    ],
                    "quick_questions": _default_quick_questions(desktop_meta, sample),
                    "question_pool": _question_pool(desktop_meta, sample),
                    "running": gid in running_set,
                    "connected": is_connected,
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

    def _question_pool(
        desktop_meta: dict[str, Any], sample: dict[str, Any]
    ) -> list[str]:
        configured = [
            str(q).strip()
            for q in (desktop_meta.get("questions") or [])
            if str(q).strip()
        ]
        if configured:
            return list(dict.fromkeys(configured))
        tips = sample.get("wiki_tips") or []
        out = [str((t.get("terms") or [""])[0]).strip() for t in tips if t.get("terms")]
        dedup = list(dict.fromkeys([q for q in out if q]))
        return dedup or ["当前阶段我该优先做什么？"]

    def _default_quick_questions(
        desktop_meta: dict[str, Any], sample: dict[str, Any]
    ) -> list[str]:
        return _question_pool(desktop_meta, sample)[:3]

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
        games_list = _build_games_payload(catalog, running_set, health, companion)

        if not hud_state.get("active_game_id") and games_list:
            hud_state["active_game_id"] = (
                health.get("active_game_id") or games_list[0]["game_id"]
            )

        personas_list = [
            {
                "id": pid,
                "name": meta[0],
                "default_nick": meta[1],
                "tag": meta[2],
                "greeting": meta[3],
                "style_desc": meta[4],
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
        await state_hub.publish_desktop_event("desktop_hud_state", dict(hud_state))
        return web.json_response({"ok": True})

    async def handle_command(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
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
            target = (games_dir / gid).resolve()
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

    async def handle_speak(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload_must_be_object"}, status=400)
        text = str(payload.get("text") or "").strip()[:220]
        if not text:
            return web.json_response({"error": "empty_text"}, status=400)
        voice_id = str(payload.get("voice_id") or VoiceSettings.load().voice_id)
        if voice_id not in ("stella", "tide", "local"):
            voice_id = "local"
        chunks: list[bytes] = []
        try:
            async for chunk in agent.llm_client.synthesize(text, voice_id):
                chunks.append(chunk)
                if sum(len(c) for c in chunks) > 48000 * 14:
                    break
        except Exception as exc:
            return web.json_response({"error": f"语音合成失败：{exc}"}, status=503)
        pcm = b"".join(chunks)
        if not pcm:
            return web.json_response({"error": "未生成有效音频"}, status=503)
        return web.Response(body=_pcm_to_wav(pcm, 24000), content_type="audio/wav")

    async def handle_save_llm(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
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
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        ok, latency_ms, message = await test_connection(cfg)
        return web.json_response(
            {"ok": ok, "latency_ms": latency_ms, "message": message}
        )

    async def handle_post_feedback(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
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
            web.post("/api/v1/desktop/speak", handle_speak),
            web.post("/api/v1/desktop/llm", handle_save_llm),
            web.post("/api/v1/desktop/llm/test", handle_test_llm),
            web.post("/api/v1/desktop/feedback", handle_post_feedback),
            web.post("/api/v1/desktop/self-check", handle_self_check),
        ]
    )
