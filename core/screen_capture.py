from __future__ import annotations
import asyncio
import base64
import ctypes
from datetime import datetime, timezone
import io
from pathlib import Path
import sys
import time
from typing import Any, Literal

from PIL import Image, ImageGrab
from pydantic import BaseModel, ConfigDict

from core.runtime_paths import ROOT
from core.adapter_base import GAMES_DIR, discover_manifests
from core.llm_client import OpenAICompatibleLlmClient


REPO_ROOT = ROOT
DEFAULT_CAPTURES_DIR = REPO_ROOT / "data" / "runtime" / "captures"

_DPI_INITIALIZED = False


def _ensure_dpi_awareness() -> None:
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    _DPI_INITIALIZED = True
    try:
        # PER_MONITOR_AWARE_V2 (-4)
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _is_all_black(image: Image.Image) -> bool:
    extrema = image.convert("RGB").getextrema()
    return all(lo == 0 and hi == 0 for lo, hi in extrema)


def _get_process_name_win32(pid: int) -> str:
    if pid <= 0 or sys.platform != "win32":
        return ""
    try:
        import psutil  # type: ignore[import-untyped]

        return psutil.Process(pid).name()
    except Exception:
        pass

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.windll.kernel32
    from ctypes import wintypes as wt

    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.CloseHandle.argtypes = (wt.HANDLE,)
    kernel32.QueryFullProcessImageNameW.argtypes = (wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD))
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf_len = ctypes.c_ulong(512)
        buf = ctypes.create_unicode_buffer(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return Path(buf.value).name
    finally:
        kernel32.CloseHandle(handle)
    return ""


class WindowMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hwnd: int
    title: str
    window_rect: tuple[int, int, int, int]
    client_rect: tuple[int, int, int, int]


def _current_window_match(hwnd: int, title: str) -> WindowMatch | None:
    from ctypes import wintypes as wt

    user32 = ctypes.windll.user32
    handle = wt.HWND(hwnd)
    if not user32.IsWindowVisible(handle) or user32.IsIconic(handle):
        return None
    rect, client, origin = wt.RECT(), wt.RECT(), wt.POINT()
    if not user32.GetWindowRect(handle, ctypes.byref(rect)):
        return None
    if not user32.GetClientRect(handle, ctypes.byref(client)) or not user32.ClientToScreen(handle, ctypes.byref(origin)):
        return None
    if client.right < 64 or client.bottom < 64:
        return None
    return WindowMatch(
        hwnd=hwnd,
        title=title,
        window_rect=(rect.left, rect.top, rect.right, rect.bottom),
        client_rect=(origin.x, origin.y, origin.x + client.right, origin.y + client.bottom),
    )


def _find_matching_window_win32(
    process_names: list[str],
    window_titles: list[str],
    *,
    require_process: bool = False,
) -> WindowMatch | None:
    if sys.platform != "win32" or (not process_names and not window_titles):
        return None

    import ctypes.wintypes as wt

    _ensure_dpi_awareness()
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    proc_targets = {p.lower() for p in process_names if p}
    title_targets = [t.lower() for t in window_titles if t]
    matches: list[tuple[int, WindowMatch]] = []

    def enum_cb(hwnd: int, _lparam: int) -> bool:
        try:
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            rect = wt.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            width = rect.right - rect.left
            height = rect.bottom - rect.top
            if width < 64 or height < 64:
                return True

            title_len = user32.GetWindowTextLengthW(hwnd)
            title = ""
            if title_len > 0:
                buf = ctypes.create_unicode_buffer(title_len + 1)
                user32.GetWindowTextW(hwnd, buf, title_len + 1)
                title = buf.value

            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            pname = _get_process_name_win32(pid.value).lower()
            title_lower = title.lower()

            proc_hit = pname in proc_targets if proc_targets and pname else False
            title_hit = any(tok in title_lower for tok in title_targets) if title_targets and title_lower else False

            if proc_hit or (title_hit and not require_process):
                win_rect = (rect.left, rect.top, rect.right, rect.bottom)
                client_rect = win_rect
                crect = wt.RECT()
                pt = wt.POINT(0, 0)
                if user32.GetClientRect(hwnd, ctypes.byref(crect)) and user32.ClientToScreen(hwnd, ctypes.byref(pt)):
                    if crect.right >= 64 and crect.bottom >= 64:
                        client_rect = (pt.x, pt.y, pt.x + crect.right, pt.y + crect.bottom)
                score = (2 if proc_hit else 0) + (1 if title_hit else 0)
                area = width * height
                matches.append(
                    (
                        score * 10_000_000 + area,
                        WindowMatch(
                            hwnd=hwnd,
                            title=title,
                            window_rect=win_rect,
                            client_rect=client_rect,
                        ),
                    )
                )
        except Exception:
            pass
        return True

    user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
    if not matches:
        return None
    matches.sort(key=lambda item: -item[0])
    return matches[0][1]


def find_game_window_rect(game_id: str, games_dir: Path | None = None) -> WindowMatch | None:
    """Locate the matching visible game window and return both window and client rects."""
    if sys.platform != "win32" or not game_id:
        return None
    manifests = discover_manifests(games_dir or GAMES_DIR)
    entry = manifests.get(game_id) or {}
    manifest = entry.get("manifest") or {}
    wc = manifest.get("window_capture")
    if not isinstance(wc, dict):
        return None
    procs = [str(p) for p in (wc.get("process_names") or []) if p]
    titles = [str(t) for t in (wc.get("window_titles") or []) if t]
    if wc.get("require_process"):
        return _find_matching_window_win32(procs, titles, require_process=True)
    return _find_matching_window_win32(procs, titles)


def diagnose_game_environment(
    game_id: str,
    *,
    game_dir: Path | None = None,
    games_dir: Path | None = None,
    hub_health: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read window, installed loader and unified telemetry status from manifest data."""
    entry = discover_manifests(games_dir).get(game_id)
    if entry is None:
        raise ValueError(f"Unknown game: {game_id}")
    manifest = entry["manifest"]
    win = find_game_window_rect(game_id, games_dir)
    metrics = ((hub_health or {}).get("connected_games") or {}).get(game_id) or {}
    checks = []
    if game_dir is not None:
        processes = (manifest.get("window_capture") or {}).get("process_names") or []
        requirements = (manifest.get("diagnostics") or {}).get("required_files") or {}
        groups = {"game_executable": processes, **requirements} if processes else requirements
        for label, candidates in groups.items():
            active = next((name for name in candidates if (game_dir / name).is_file()), None)
            disabled = next((name for name in candidates if (game_dir / (name + ".disabled")).is_file()), None)
            checks.append(
                {
                    "component": label,
                    "status": "present" if active else "disabled" if disabled else "missing",
                    "file": active or disabled,
                    "candidates": candidates,
                }
            )
    return {
        "game_id": game_id,
        "window_found": win is not None,
        "hub_reachable": hub_health is not None,
        "telemetry_connected": metrics.get("connected"),
        "telemetry_hz": metrics.get("hz"),
        "last_frame_age_sec": metrics.get("last_seen_age_sec"),
        "loader_checks": checks,
    }


def _capture_hwnd_printwindow_win32(hwnd: int, rect: tuple[int, int, int, int]) -> Image.Image | None:
    if sys.platform != "win32":
        return None
    import ctypes.wintypes as wt

    left, top, right, bottom = rect
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return None

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    user32.GetWindowDC.argtypes = (wt.HWND,)
    user32.GetWindowDC.restype = wt.HDC
    user32.ReleaseDC.argtypes = (wt.HWND, wt.HDC)
    user32.PrintWindow.argtypes = (wt.HWND, wt.HDC, wt.UINT)
    gdi32.CreateCompatibleDC.argtypes = (wt.HDC,)
    gdi32.CreateCompatibleDC.restype = wt.HDC
    gdi32.CreateCompatibleBitmap.argtypes = (wt.HDC, ctypes.c_int, ctypes.c_int)
    gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    gdi32.SelectObject.argtypes = (wt.HDC, wt.HGDIOBJ)
    gdi32.SelectObject.restype = wt.HGDIOBJ
    gdi32.DeleteObject.argtypes = (wt.HGDIOBJ,)
    gdi32.DeleteDC.argtypes = (wt.HDC,)
    gdi32.GetDIBits.argtypes = (wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT)

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wt.DWORD),
            ("biWidth", wt.LONG),
            ("biHeight", wt.LONG),
            ("biPlanes", wt.WORD),
            ("biBitCount", wt.WORD),
            ("biCompression", wt.DWORD),
            ("biSizeImage", wt.DWORD),
            ("biXPelsPerMeter", wt.LONG),
            ("biYPelsPerMeter", wt.LONG),
            ("biClrUsed", wt.DWORD),
            ("biClrImportant", wt.DWORD),
        ]

    hwnd_dc = user32.GetWindowDC(hwnd)
    if not hwnd_dc:
        return None
    mem_dc = None
    bmp = None
    old_obj = None
    try:
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        if not mem_dc:
            return None
        bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
        if not bmp:
            return None
        old_obj = gdi32.SelectObject(mem_dc, bmp)
        # PW_RENDERFULLCONTENT = 2
        ok = user32.PrintWindow(hwnd, mem_dc, 2)
        if not ok:
            ok = user32.PrintWindow(hwnd, mem_dc, 0)
        if not ok:
            return None

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        gdi32.SelectObject(mem_dc, old_obj)
        old_obj = None
        buf = ctypes.create_string_buffer(width * height * 4)
        lines = gdi32.GetDIBits(mem_dc, bmp, 0, height, buf, ctypes.byref(bmi), 0)
        if lines == 0:
            return None
        return Image.frombuffer("RGBA", (width, height), buf.raw, "raw", "BGRA", 0, 1).convert("RGB")
    finally:
        if old_obj and mem_dc:
            gdi32.SelectObject(mem_dc, old_obj)
        if bmp:
            gdi32.DeleteObject(bmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(hwnd, hwnd_dc)


class CapturedFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    source: Literal["override_file", "override_base64", "game_window", "primary_screen", "unavailable"]
    width: int | None = None
    height: int | None = None
    mime_type: str = "image/jpeg"
    image_base64: str | None = None
    saved_path: str | None = None
    window_title: str | None = None
    error: str | None = None

    def metadata_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude={"image_base64"})


class ScreenCaptureService:
    """Game-agnostic on-demand single-frame screen capture and optional VLM analyzer."""

    def __init__(
        self,
        games_dir: Path | None = None,
        captures_dir: Path | None = None,
        max_dim: int = 1280,
        jpeg_quality: int = 80,
        llm_client: OpenAICompatibleLlmClient | None = None,
    ) -> None:
        self.games_dir = games_dir or GAMES_DIR
        self.captures_dir = captures_dir or DEFAULT_CAPTURES_DIR
        self.max_dim = max_dim
        self.jpeg_quality = jpeg_quality
        self.llm_client = llm_client

    def _window_hints(self, game_id: str) -> tuple[list[str], list[str]]:
        manifests = discover_manifests(self.games_dir)
        entry = manifests.get(game_id) or {}
        manifest = entry.get("manifest") or {}
        wc = manifest.get("window_capture")
        if not isinstance(wc, dict):
            return [], []
        procs = [str(p) for p in (wc.get("process_names") or []) if p]
        titles = [str(t) for t in (wc.get("window_titles") or []) if t]
        return procs, titles

    def _encode_and_optionally_save(
        self,
        image: Image.Image,
        game_id: str,
        source: Literal["override_file", "override_base64", "game_window", "primary_screen"],
        *,
        window_title: str | None = None,
        save: bool = True,
    ) -> CapturedFrame:
        rgb = image.convert("RGB")
        w, h = rgb.size
        if max(w, h) > self.max_dim:
            scale = self.max_dim / float(max(w, h))
            new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
            rgb = rgb.resize(new_size, Image.Resampling.LANCZOS)
        out_w, out_h = rgb.size

        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=self.jpeg_quality, optimize=True)
        raw_bytes = buf.getvalue()
        b64 = base64.b64encode(raw_bytes).decode("ascii")

        saved_path: str | None = None
        if save:
            self.captures_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
            safe_gid = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in game_id)
            out_file = self.captures_dir / f"{safe_gid}_{stamp}.jpg"
            out_file.write_bytes(raw_bytes)
            saved_path = str(out_file)

        return CapturedFrame(
            ok=True,
            source=source,
            width=out_w,
            height=out_h,
            mime_type="image/jpeg",
            image_base64=b64,
            saved_path=saved_path,
            window_title=window_title,
        )

    def capture_foreground(self, game_id: str) -> CapturedFrame:
        """Automatic samples must stay inside a verified foreground game client."""
        unavailable = CapturedFrame(ok=False, source="unavailable", error="foreground_unavailable")
        if sys.platform != "win32":
            return unavailable
        from ctypes import wintypes as wt

        _ensure_dpi_awareness()
        procs, titles = self._window_hints(game_id)
        window = _find_matching_window_win32(procs, titles, require_process=True)
        foreground = ctypes.windll.user32.GetForegroundWindow
        foreground.restype = wt.HWND
        if not window or foreground() != window.hwnd:
            return unavailable
        image = ImageGrab.grab(bbox=window.client_rect, all_screens=True, include_layered_windows=False)
        if (
            foreground() != window.hwnd
            or _current_window_match(window.hwnd, window.title) != window
            or _is_all_black(image)
        ):
            return unavailable
        return self._encode_and_optionally_save(image, game_id, "game_window", save=False)

    def capture(
        self,
        game_id: str,
        *,
        image_path: str | Path | None = None,
        image_base64: str | None = None,
        save: bool = True,
        game_only: bool = False,
    ) -> CapturedFrame:
        if game_only:
            image_path = image_base64 = None
            save = False
        if image_base64:
            try:
                raw_b64 = image_base64.strip()
                if raw_b64.startswith("data:") and "," in raw_b64:
                    raw_b64 = raw_b64.split(",", 1)[1]
                decoded = base64.b64decode(raw_b64)
                with Image.open(io.BytesIO(decoded)) as img:
                    return self._encode_and_optionally_save(
                        img, game_id, "override_base64", save=save
                    )
            except Exception as exc:
                return CapturedFrame(
                    ok=False,
                    source="unavailable",
                    error=f"invalid_image_base64: {exc}",
                )

        if image_path is not None:
            path = Path(image_path)
            if not path.is_file():
                return CapturedFrame(
                    ok=False,
                    source="unavailable",
                    error=f"image_path_not_found: {path}",
                )
            try:
                with Image.open(path) as img:
                    return self._encode_and_optionally_save(
                        img, game_id, "override_file", save=save
                    )
            except Exception as exc:
                return CapturedFrame(
                    ok=False,
                    source="unavailable",
                    error=f"invalid_image_file: {exc}",
                )

        last_err: str | None = None
        entry = discover_manifests(self.games_dir).get(game_id) or {}
        window_options = (entry.get("manifest") or {}).get("window_capture") or {}
        window_only = bool(window_options.get("window_only", False))
        if sys.platform == "win32":
            _ensure_dpi_awareness()
            procs, titles = self._window_hints(game_id)
            if game_only:
                win = _find_matching_window_win32(procs, [])
            elif window_options.get("require_process"):
                win = _find_matching_window_win32(procs, titles, require_process=True)
            else:
                win = _find_matching_window_win32(procs, titles)
            if game_only and win and ctypes.windll.user32.GetForegroundWindow() != win.hwnd:
                win = None
            if win is not None:
                if not game_only:
                    try:
                        if not window_only or ctypes.windll.user32.GetForegroundWindow() == win.hwnd:
                            grabbed = ImageGrab.grab(bbox=win.client_rect, all_screens=True)
                            if not _is_all_black(grabbed):
                                return self._encode_and_optionally_save(
                                    grabbed,
                                    game_id,
                                    "game_window",
                                    window_title=win.title,
                                    save=save,
                                )
                            last_err = "window_grab_black_frame"
                    except Exception as exc:
                        last_err = str(exc)

                try:
                    pw_img = _capture_hwnd_printwindow_win32(win.hwnd, win.window_rect)
                    if pw_img is not None:
                        wl, wt, wr, wb = win.window_rect
                        cl, ct, cr, cb = win.client_rect
                        crop_box = (
                            max(0, cl - wl),
                            max(0, ct - wt),
                            min(pw_img.width, cr - wl),
                            min(pw_img.height, cb - wt),
                        )
                        if crop_box[2] - crop_box[0] >= 64 and crop_box[3] - crop_box[1] >= 64:
                            pw_img = pw_img.crop(crop_box)
                    if pw_img is not None and not _is_all_black(pw_img):
                        return self._encode_and_optionally_save(
                            pw_img,
                            game_id,
                            "game_window",
                            window_title=win.title,
                            save=save,
                        )
                except Exception as exc:
                    last_err = str(exc)

        if game_only:
            return CapturedFrame(ok=False, source="unavailable", error="game_window_unavailable")
        if window_only:
            return CapturedFrame(ok=False, source="unavailable", error=last_err or "game_window_unavailable")

        try:
            screen_img = ImageGrab.grab()
            return self._encode_and_optionally_save(
                screen_img,
                game_id,
                "primary_screen",
                save=save,
            )
        except Exception as exc:
            err_msg = str(exc)
            if last_err and last_err != err_msg:
                err_msg = f"{last_err}; fallback={err_msg}"
            return CapturedFrame(
                ok=False,
                source="unavailable",
                error=err_msg,
            )

    async def capture_and_analyze(
        self,
        game_id: str,
        prompt: str,
        *,
        image_path: str | None = None,
        image_base64: str | None = None,
    ) -> dict[str, Any]:
        captured = await asyncio.to_thread(
            self.capture,
            game_id,
            image_path=image_path,
            image_base64=image_base64,
            save=True,
        )
        result: dict[str, Any] = {
            "capture": captured.metadata_dict(),
            "analysis": None,
            "latency_ms": None,
        }
        if not captured.ok or not captured.image_base64:
            return result
        if self.llm_client is None or not self.llm_client.is_configured:
            return result

        t0 = time.perf_counter()
        llm_resp = await self.llm_client.chat(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{captured.mime_type};base64,{captured.image_base64}"
                            },
                        },
                    ],
                }
            ],
            max_tokens=768,
        )
        result["analysis"] = llm_resp.content
        result["latency_ms"] = round((time.perf_counter() - t0) * 1000)
        return result
