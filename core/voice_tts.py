"""Speed-first, pluggable streaming TTS engine.

Priority in auto mode:
1. User-configured paid/custom TTS (Doubao Seed-TTS 2.0 or OpenAI-compatible /audio/speech)
2. DeepSeek fast streaming /v1/tools/tts (~0.9s TTFB, 24 kHz PCM) when LLM API key is configured
3. Edge-TTS 4-persona Neural voices (free zero-key fallback, avoids mechanical SAPI)
4. Windows SAPI local offline voice (last resort when completely offline)

Every backend yields 24 kHz mono signed 16-bit little-endian PCM chunks (1920 B = 40 ms).
"""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, AsyncIterator, Literal
from urllib.parse import urlsplit
import uuid

import aiohttp
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict

from core.companion_config import CompanionConfig, atomic_text
from core.http_client import http_connector
from core.runtime_paths import ROOT

REPO_ROOT = ROOT
DEFAULT_DOUBAO_ENDPOINT = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
DEFAULT_DOUBAO_RESOURCE_ID = "seed-tts-2.0"
DEFAULT_OPENAI_TTS_ENDPOINT = "https://api.openai.com/v1/audio/speech"
DEFAULT_OPENAI_TTS_MODEL = "tts-1"
PCM_CHUNK_BYTES = 1920  # 40 ms @ 24 kHz mono 16-bit LE

TtsProviderMode = Literal["auto", "deepseek", "doubao", "openai_compat", "edge", "legacy", "local"]


class TtsProviderError(RuntimeError):
    """Raised when an upstream cloud/network TTS provider fails."""


@dataclass(frozen=True)
class VoiceProfile:
    id: str
    label: str
    short_label: str
    deepseek_voice: str
    doubao_speaker: str
    doubao_speaker_name: str
    doubao_context: str
    doubao_speech_rate: int
    openai_voice: str
    edge_voice: str
    edge_voice_name: str
    edge_rate: str
    edge_pitch: str


PERSONA_VOICE_PROFILES: dict[str, VoiceProfile] = {
    "warm_friend": VoiceProfile(
        id="warm_friend",
        label="小引 · 暖心老友",
        short_label="小引 · 暖心",
        deepseek_voice="stella",
        doubao_speaker="zh_female_cancan_uranus_bigtts",
        doubao_speaker_name="豆包 灿灿 2.0",
        doubao_context="请用温暖亲切、像熟人老友在沙发旁聊天一样轻松自然的语气说话。",
        doubao_speech_rate=0,
        openai_voice="nova",
        edge_voice="zh-CN-XiaoxiaoNeural",
        edge_voice_name="微软 晓晓",
        edge_rate="+0%",
        edge_pitch="+0Hz",
    ),
    "tactical_coach": VoiceProfile(
        id="tactical_coach",
        label="阿策 · 冷静战术参谋",
        short_label="阿策 · 战术",
        deepseek_voice="tide",
        doubao_speaker="zh_male_m191_uranus_bigtts",
        doubao_speaker_name="豆包 云舟 2.0",
        doubao_context="请用冷静沉稳、干脆利落、带战术掌控感的语气说话。",
        doubao_speech_rate=8,
        openai_voice="onyx",
        edge_voice="zh-CN-YunjianNeural",
        edge_voice_name="微软 云健",
        edge_rate="+6%",
        edge_pitch="-2Hz",
    ),
    "banter_buddy": VoiceProfile(
        id="banter_buddy",
        label="乐乐 · 幽默开黑搭子",
        short_label="乐乐 · 开黑",
        deepseek_voice="stella",
        doubao_speaker="zh_female_vv_uranus_bigtts",
        doubao_speaker_name="豆包 Vivi 2.0",
        doubao_context="请用轻松活泼、带一点笑意、像熟人开黑搭子互相调侃的语气说话。",
        doubao_speech_rate=6,
        openai_voice="shimmer",
        edge_voice="zh-CN-YunxiNeural",
        edge_voice_name="微软 云希",
        edge_rate="+6%",
        edge_pitch="+2Hz",
    ),
    "concise_wiki": VoiceProfile(
        id="concise_wiki",
        label="简简 · 极简干货百科",
        short_label="简简 · 百科",
        deepseek_voice="stella",
        doubao_speaker="zh_female_xiaohe_uranus_bigtts",
        doubao_speaker_name="豆包 小何 2.0",
        doubao_context="请用清晰克制、冷静客观、语速干练无多余情绪的百科播报语气说话。",
        doubao_speech_rate=10,
        openai_voice="alloy",
        edge_voice="zh-CN-XiaoyiNeural",
        edge_voice_name="微软 晓伊",
        edge_rate="+8%",
        edge_pitch="+0Hz",
    ),
}

LEGACY_VOICE_TO_PERSONA: dict[str, str] = {
    "stella": "warm_friend",
    "tide": "tactical_coach",
}

TTS_PRESETS: list[dict[str, Any]] = [
    {
        "id": "deepseek_fast",
        "name": "DeepSeek 默认高速",
        "note": "复用已有密钥 · ~0.9s 秒答 · 推荐默认",
        "provider": "auto",
    },
    {
        "id": "doubao_2",
        "name": "豆包 Seed-TTS 2.0",
        "note": "火山引擎原生流式 · 4 性格专属音色与情绪",
        "provider": "doubao",
        "doubao_endpoint": DEFAULT_DOUBAO_ENDPOINT,
        "doubao_resource_id": DEFAULT_DOUBAO_RESOURCE_ID,
    },
    {
        "id": "siliconflow_cosyvoice",
        "name": "硅基流动 / CosyVoice",
        "note": "OpenAI 兼容接口 · 自由填音色 ID",
        "provider": "openai_compat",
        "openai_endpoint": "https://api.siliconflow.cn/v1/audio/speech",
        "openai_model": "FunAudioLLM/CosyVoice2-0.5B",
    },
    {
        "id": "openai_tts",
        "name": "OpenAI / 通用兼容",
        "note": "支持 OpenAI、Fish、百炼等标准 /audio/speech",
        "provider": "openai_compat",
        "openai_endpoint": DEFAULT_OPENAI_TTS_ENDPOINT,
        "openai_model": DEFAULT_OPENAI_TTS_MODEL,
    },
    {
        "id": "local_tts_server",
        "name": "本地自建 TTS 网关",
        "note": "VoxCPM / CosyVoice / IndexTTS 本机 HTTP",
        "provider": "openai_compat",
        "openai_endpoint": "http://127.0.0.1:8080/v1/audio/speech",
        "openai_model": "tts-1",
    },
    {
        "id": "edge_free",
        "name": "Edge 免费四音色",
        "note": "0 费用免 Key · 速度约 2 秒",
        "provider": "edge",
    },
]

VOICE_OPTIONS: list[dict[str, str]] = [
    {
        "id": "auto",
        "label": "跟随性格自动切换",
        "short_label": "随性格自动",
        "desc": "优先高速语音，配置付费 TTS 后自动匹配 4 种性格专属音色",
    },
    *[
        {
            "id": p.id,
            "label": p.label,
            "short_label": p.short_label,
            "desc": f"豆包：{p.doubao_speaker_name} · DeepSeek：{p.deepseek_voice}",
            "doubao_speaker": p.doubao_speaker,
            "deepseek_voice": p.deepseek_voice,
            "openai_voice": p.openai_voice,
            "edge_voice": p.edge_voice,
        }
        for p in PERSONA_VOICE_PROFILES.values()
    ],
    {
        "id": "local",
        "label": "Windows 本地离线语音",
        "short_label": "本地离线",
        "desc": "无需联网，使用系统自带离线合成",
    },
]


class TtsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: TtsProviderMode = "auto"
    doubao_endpoint: str = DEFAULT_DOUBAO_ENDPOINT
    doubao_resource_id: str = DEFAULT_DOUBAO_RESOURCE_ID
    doubao_app_id: str | None = None
    doubao_access_token: str | None = None
    doubao_api_key: str | None = None
    openai_endpoint: str = DEFAULT_OPENAI_TTS_ENDPOINT
    openai_model: str = DEFAULT_OPENAI_TTS_MODEL
    openai_api_key: str | None = None
    voice_warm_friend: str = ""
    voice_tactical_coach: str = ""
    voice_banter_buddy: str = ""
    voice_concise_wiki: str = ""
    timeout_sec: float = 25.0

    @property
    def doubao_configured(self) -> bool:
        return bool(self.doubao_api_key) or bool(
            self.doubao_app_id and self.doubao_access_token
        )

    @property
    def openai_configured(self) -> bool:
        host = urlsplit(self.openai_endpoint).hostname
        return bool(self.openai_api_key) or host in ("127.0.0.1", "localhost", "::1")

    def custom_voice_for(self, persona_id: str) -> str:
        return str(getattr(self, f"voice_{persona_id}", "") or "").strip()


def _validate_http_url(raw: str, label: str) -> None:
    endpoint = (raw or "").strip()
    url = urlsplit(endpoint)
    if (
        not endpoint
        or url.port == 0
        or any(ch.isspace() or ch == chr(92) for ch in endpoint)
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or (
            url.scheme != "https"
            and not (
                url.scheme == "http"
                and url.hostname in ("localhost", "127.0.0.1", "::1")
            )
        )
    ):
        raise ValueError(f"{label}地址无效，请使用 HTTPS 或本机 HTTP 地址。")


def validate_tts_config(config: TtsConfig) -> TtsConfig:
    _validate_http_url(config.doubao_endpoint, "豆包语音接口")
    _validate_http_url(config.openai_endpoint, "自定义兼容语音接口")
    fields = (
        config.doubao_endpoint,
        config.doubao_resource_id,
        config.doubao_app_id or "",
        config.doubao_access_token or "",
        config.doubao_api_key or "",
        config.openai_endpoint,
        config.openai_model,
        config.openai_api_key or "",
        config.voice_warm_friend,
        config.voice_tactical_coach,
        config.voice_banter_buddy,
        config.voice_concise_wiki,
    )
    if any(any(ch in value for ch in "\r\n\0") for value in fields):
        raise ValueError("语音配置不能包含换行符或控制字符。")
    if not config.doubao_resource_id.strip():
        raise ValueError("请填写豆包语音资源 ID（默认 seed-tts-2.0）。")
    if bool(config.doubao_app_id) ^ bool(config.doubao_access_token):
        if not config.doubao_api_key:
            raise ValueError("豆包 AppID 与 Access Token 需要成对填写（或改填单 Key）。")
    if config.provider == "openai_compat":
        if not config.openai_model.strip():
            raise ValueError("请填写自定义语音接口的模型名称。")
        if not config.openai_configured:
            raise ValueError("请填写自定义语音接口的 API Key，或使用本机 HTTP 地址。")
    return config


def _default_env_path() -> Path:
    llm_mod = sys.modules.get("core.llm_client")
    base = getattr(llm_mod, "REPO_ROOT", None) if llm_mod is not None else None
    if isinstance(base, Path) and base != ROOT:
        return base / ".env"
    return REPO_ROOT / ".env"


def load_tts_config(env_path: Path | None = None) -> TtsConfig:
    resolved_env = env_path or _default_env_path()
    raw = (
        dotenv_values(resolved_env, interpolate=False) if resolved_env.is_file() else {}
    )

    def setting(name: str, default: str = "") -> str:
        val = raw.get(name)
        if val is None:
            val = os.getenv(name, default)
        return str(val or "").strip()

    provider_raw = setting("TTS_PROVIDER", "auto").lower()
    valid_providers = ("auto", "deepseek", "doubao", "openai_compat", "edge", "legacy", "local")
    provider: TtsProviderMode = (
        provider_raw  # type: ignore[assignment]
        if provider_raw in valid_providers
        else "auto"
    )
    return TtsConfig(
        provider=provider,
        doubao_endpoint=setting("DOUBAO_TTS_ENDPOINT", DEFAULT_DOUBAO_ENDPOINT) or DEFAULT_DOUBAO_ENDPOINT,
        doubao_resource_id=setting("DOUBAO_TTS_RESOURCE_ID", DEFAULT_DOUBAO_RESOURCE_ID) or DEFAULT_DOUBAO_RESOURCE_ID,
        doubao_app_id=setting("DOUBAO_TTS_APP_ID") or None,
        doubao_access_token=setting("DOUBAO_TTS_ACCESS_TOKEN") or None,
        doubao_api_key=setting("DOUBAO_TTS_API_KEY") or None,
        openai_endpoint=setting("TTS_OPENAI_ENDPOINT", DEFAULT_OPENAI_TTS_ENDPOINT) or DEFAULT_OPENAI_TTS_ENDPOINT,
        openai_model=setting("TTS_OPENAI_MODEL", DEFAULT_OPENAI_TTS_MODEL) or DEFAULT_OPENAI_TTS_MODEL,
        openai_api_key=setting("TTS_OPENAI_API_KEY") or None,
        voice_warm_friend=setting("TTS_VOICE_WARM_FRIEND"),
        voice_tactical_coach=setting("TTS_VOICE_TACTICAL_COACH"),
        voice_banter_buddy=setting("TTS_VOICE_BANTER_BUDDY"),
        voice_concise_wiki=setting("TTS_VOICE_CONCISE_WIKI"),
    )


def save_tts_config(config: TtsConfig, path: Path | None = None) -> None:
    validate_tts_config(config)
    target = path or _default_env_path()
    fields = {
        "TTS_PROVIDER": config.provider,
        "DOUBAO_TTS_ENDPOINT": config.doubao_endpoint.strip(),
        "DOUBAO_TTS_RESOURCE_ID": config.doubao_resource_id.strip(),
        "DOUBAO_TTS_APP_ID": config.doubao_app_id or "",
        "DOUBAO_TTS_ACCESS_TOKEN": config.doubao_access_token or "",
        "DOUBAO_TTS_API_KEY": config.doubao_api_key or "",
        "TTS_OPENAI_ENDPOINT": config.openai_endpoint.strip(),
        "TTS_OPENAI_MODEL": config.openai_model.strip(),
        "TTS_OPENAI_API_KEY": config.openai_api_key or "",
        "TTS_VOICE_WARM_FRIEND": config.voice_warm_friend.strip(),
        "TTS_VOICE_TACTICAL_COACH": config.voice_tactical_coach.strip(),
        "TTS_VOICE_BANTER_BUDDY": config.voice_banter_buddy.strip(),
        "TTS_VOICE_CONCISE_WIKI": config.voice_concise_wiki.strip(),
    }
    lines = (
        target.read_text(encoding="utf-8-sig").splitlines() if target.exists() else []
    )
    lines = [
        line
        for line in lines
        if not re.match(r"^\s*(?:export\s+)?(" + "|".join(fields) + r")\s*=", line)
    ]
    lines.extend(k + "=" + json.dumps(v, ensure_ascii=False) for k, v in fields.items())
    atomic_text(target, "\n".join(lines) + "\n")


def can_auto_deepseek(llm):
    host = (urlsplit(llm.base_url).hostname or "").lower().rstrip(".")
    return bool(llm.api_key) and (host == "deepseek.com" or host.endswith(".deepseek.com"))


def active_tts_engine_info(
    cfg: TtsConfig, *, has_llm_key: bool = False
) -> dict[str, Any]:
    if cfg.provider == "local":
        return {
            "active_engine": "local",
            "label": "Windows 本地离线语音",
            "doubao_configured": cfg.doubao_configured,
            "openai_configured": cfg.openai_configured,
        }
    if cfg.provider == "doubao" or (cfg.provider == "auto" and cfg.doubao_configured):
        if cfg.doubao_configured:
            return {
                "active_engine": "doubao",
                "label": "豆包 Seed-TTS 2.0（高速直出 · 4 性格音色）",
                "doubao_configured": True,
                "openai_configured": cfg.openai_configured,
            }
    if cfg.provider == "openai_compat" or (
        cfg.provider == "auto" and cfg.openai_configured
    ):
        if cfg.openai_configured:
            return {
                "active_engine": "openai_compat",
                "label": f"自定义语音接口（{cfg.openai_model} · 4 性格音色）",
                "doubao_configured": cfg.doubao_configured,
                "openai_configured": True,
            }
    if cfg.provider in ("deepseek", "legacy"):
        return {
            "active_engine": "deepseek",
            "label": "DeepSeek 高速流式语音（~0.9s）",
            "doubao_configured": cfg.doubao_configured,
            "openai_configured": cfg.openai_configured,
        }
    if cfg.provider == "auto" and has_llm_key:
        return {
            "active_engine": "deepseek",
            "label": "DeepSeek 默认高速语音（~0.9s · 已自动优先）",
            "doubao_configured": False,
            "openai_configured": False,
        }
    return {
        "active_engine": "edge",
        "label": "Edge 神经语音保底（免 Key · 4 性格音色）",
        "doubao_configured": cfg.doubao_configured,
        "openai_configured": cfg.openai_configured,
    }


def resolve_voice_profile(
    voice_id: str | None, persona_id: str | None = None
) -> tuple[str, VoiceProfile]:
    vid = str(voice_id or "auto").strip()
    if vid in PERSONA_VOICE_PROFILES:
        return vid, PERSONA_VOICE_PROFILES[vid]
    if vid in LEGACY_VOICE_TO_PERSONA:
        mapped = LEGACY_VOICE_TO_PERSONA[vid]
        return mapped, PERSONA_VOICE_PROFILES[mapped]
    effective_persona = (
        persona_id
        if persona_id in PERSONA_VOICE_PROFILES
        else CompanionConfig.load().persona_id
    )
    if effective_persona not in PERSONA_VOICE_PROFILES:
        effective_persona = "warm_friend"
    return effective_persona, PERSONA_VOICE_PROFILES[effective_persona]


def _doubao_headers(cfg: TtsConfig) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "X-Api-Resource-Id": cfg.doubao_resource_id.strip() or DEFAULT_DOUBAO_RESOURCE_ID,
        "X-Api-Request-Id": str(uuid.uuid4()),
    }
    if cfg.doubao_api_key:
        headers["X-Api-Key"] = cfg.doubao_api_key
    else:
        headers["X-Api-App-Id"] = cfg.doubao_app_id or ""
        headers["X-Api-Access-Key"] = cfg.doubao_access_token or ""
    return headers


def _doubao_payload(text: str, profile: VoiceProfile, cfg: TtsConfig) -> dict[str, Any]:
    speaker = cfg.custom_voice_for(profile.id) or profile.doubao_speaker
    req_params: dict[str, Any] = {
        "text": text,
        "speaker": speaker,
        "audio_params": {
            "format": "pcm",
            "sample_rate": 24000,
            "speech_rate": profile.doubao_speech_rate,
        },
    }
    if profile.doubao_context:
        req_params["context_texts"] = [profile.doubao_context]
    return {
        "user": {"uid": "yinluren"},
        "req_params": req_params,
    }


async def synthesize_doubao(
    session: aiohttp.ClientSession,
    cfg: TtsConfig,
    text: str,
    profile: VoiceProfile,
) -> AsyncIterator[bytes]:
    """Stream 24 kHz mono 16-bit LE PCM from Volcengine Doubao Seed-TTS 2.0 V3 HTTP API."""
    if not cfg.doubao_configured:
        raise TtsProviderError("doubao_not_configured")
    validate_tts_config(cfg)
    timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=cfg.timeout_sec)
    headers = _doubao_headers(cfg)
    payload = _doubao_payload(text, profile, cfg)
    line_buf = bytearray()
    pcm_buf = bytearray()
    emitted = 0

    def _consume_line(raw_line: bytes) -> tuple[bool, bytes]:
        stripped = raw_line.strip()
        if not stripped:
            return False, b""
        if stripped.startswith(b"data:"):
            stripped = stripped[5:].strip()
            if not stripped or stripped == b"[DONE]":
                return True, b""
        try:
            packet = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TtsProviderError("doubao_invalid_json") from exc
        if not isinstance(packet, dict):
            return False, b""
        code = packet.get("code")
        if code == 20000000:
            return True, b""
        if code not in (None, 0):
            msg = str(packet.get("message") or packet.get("msg") or "unknown")
            raise TtsProviderError(f"doubao_error_{code}:{msg}")
        data_b64 = packet.get("data")
        if isinstance(data_b64, str) and data_b64:
            try:
                return False, base64.b64decode(data_b64)
            except ValueError as exc:
                raise TtsProviderError("doubao_invalid_base64") from exc
        return False, b""

    async with session.post(
        cfg.doubao_endpoint.strip(),
        allow_redirects=False,
        headers=headers,
        json=payload,
        timeout=timeout,
    ) as response:
        if response.status != 200:
            detail = (await response.text())[:180].strip()
            raise TtsProviderError(f"doubao_http_{response.status}:{detail}")
        done = False
        async for raw in response.content.iter_any():
            if not raw:
                continue
            line_buf.extend(raw)
            while True:
                nl = line_buf.find(b"\n")
                if nl < 0:
                    break
                raw_line = bytes(line_buf[:nl])
                del line_buf[: nl + 1]
                done, decoded = _consume_line(raw_line)
                if decoded:
                    pcm_buf.extend(decoded)
                    while len(pcm_buf) >= PCM_CHUNK_BYTES:
                        chunk = bytes(pcm_buf[:PCM_CHUNK_BYTES])
                        del pcm_buf[:PCM_CHUNK_BYTES]
                        emitted += len(chunk)
                        yield chunk
                if done:
                    break
            if done:
                break
        if not done and line_buf.strip():
            _, decoded = _consume_line(bytes(line_buf))
            if decoded:
                pcm_buf.extend(decoded)
        even_len = len(pcm_buf) - (len(pcm_buf) % 2)
        if even_len > 0:
            tail = bytes(pcm_buf[:even_len])
            emitted += len(tail)
            for idx in range(0, len(tail), PCM_CHUNK_BYTES):
                yield tail[idx : idx + PCM_CHUNK_BYTES]
    if emitted == 0:
        raise TtsProviderError("doubao_empty_audio")


def _decode_encoded_audio_to_pcm24k(audio_bytes: bytes) -> bytes:
    """Decode MP3/WAV/FLAC/OGG bytes to 24 kHz mono signed 16-bit LE PCM."""
    if not audio_bytes:
        return b""
    try:
        import miniaudio

    except ImportError:
        pass
    else:
        try:
            return miniaudio.decode(
                audio_bytes,
                output_format=miniaudio.SampleFormat.SIGNED16,
                nchannels=1,
                sample_rate=24000,
            ).samples.tobytes()
        except miniaudio.MiniaudioError as exc:
            raise TtsProviderError("audio_decode_failed") from exc
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TtsProviderError("audio_decoder_unavailable")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-f",
            "s16le",
            "-ac",
            "1",
            "-ar",
            "24000",
            "pipe:1",
        ],
        input=audio_bytes,
        capture_output=True,
        timeout=15,
        creationflags=creationflags,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise TtsProviderError("audio_ffmpeg_decode_failed")
    return proc.stdout


def _looks_like_encoded_container(content_type: str, head: bytes) -> bool:
    ct = (content_type or "").lower()
    if any(k in ct for k in ("mpeg", "mp3", "wav", "ogg", "opus", "flac", "aac", "mp4")):
        return True
    if head.startswith((b"RIFF", b"ID3", b"OggS", b"fLaC")):
        return True
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return True
    return False


async def synthesize_openai_compat(
    session: aiohttp.ClientSession,
    cfg: TtsConfig,
    text: str,
    profile: VoiceProfile,
) -> AsyncIterator[bytes]:
    """Stream 24 kHz PCM from any OpenAI-compatible /v1/audio/speech endpoint."""
    if not cfg.openai_configured:
        raise TtsProviderError("openai_tts_not_configured")
    validate_tts_config(cfg)
    voice_name = cfg.custom_voice_for(profile.id) or profile.openai_voice
    headers = {"Content-Type": "application/json"}
    if cfg.openai_api_key:
        headers["Authorization"] = f"Bearer {cfg.openai_api_key}"
    payload = {
        "model": cfg.openai_model.strip(),
        "input": text,
        "voice": voice_name,
        "response_format": "pcm",
    }
    timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=cfg.timeout_sec)
    async with session.post(
        cfg.openai_endpoint.strip(),
        allow_redirects=False,
        headers=headers,
        json=payload,
        timeout=timeout,
    ) as response:
        if response.status != 200:
            detail = (await response.text())[:180].strip()
            raise TtsProviderError(f"openai_tts_http_{response.status}:{detail}")
        ct = (response.content_type or "").lower()
        if "json" in ct or "text/" in ct:
            raise TtsProviderError("openai_tts_unexpected_content_type")
        it = response.content.iter_chunked(PCM_CHUNK_BYTES)
        first = b""
        async for chunk in it:
            if chunk:
                first = chunk
                break
        if not first:
            raise TtsProviderError("openai_tts_empty_audio")
        if _looks_like_encoded_container(ct, first[:8]):
            raw = bytearray(first)
            async for chunk in it:
                if chunk:
                    raw.extend(chunk)
            pcm = await asyncio.to_thread(_decode_encoded_audio_to_pcm24k, bytes(raw))
            even_len = len(pcm) - (len(pcm) % 2)
            if even_len <= 0:
                raise TtsProviderError("openai_tts_empty_pcm")
            for idx in range(0, even_len, PCM_CHUNK_BYTES):
                yield pcm[idx : idx + PCM_CHUNK_BYTES]
            return
        # Raw 24 kHz PCM streaming directly with zero buffering delay.
        carry = bytearray(first)
        while len(carry) >= PCM_CHUNK_BYTES:
            yield bytes(carry[:PCM_CHUNK_BYTES])
            del carry[:PCM_CHUNK_BYTES]
        async for chunk in it:
            if not chunk:
                continue
            carry.extend(chunk)
            while len(carry) >= PCM_CHUNK_BYTES:
                yield bytes(carry[:PCM_CHUNK_BYTES])
                del carry[:PCM_CHUNK_BYTES]
        even_len = len(carry) - (len(carry) % 2)
        if even_len > 0:
            yield bytes(carry[:even_len])


async def synthesize_edge(
    text: str, profile: VoiceProfile
) -> AsyncIterator[bytes]:
    """Synthesize via Microsoft Edge Neural TTS and decode to 24 kHz mono 16-bit PCM."""
    try:
        import edge_tts
    except ImportError as exc:
        raise TtsProviderError("edge_tts_not_installed") from exc

    conn = http_connector()
    mp3 = bytearray()
    try:
        communicate = edge_tts.Communicate(
            text,
            profile.edge_voice,
            rate=profile.edge_rate,
            pitch=profile.edge_pitch,
            connector=conn,
            connect_timeout=8,
            receive_timeout=20,
            max_retries=1,
        )
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                mp3.extend(chunk["data"])
    except Exception as exc:
        raise TtsProviderError(f"edge_tts_failed:{type(exc).__name__}") from exc
    finally:
        await conn.close()

    if not mp3:
        raise TtsProviderError("edge_empty_audio")
    pcm = await asyncio.to_thread(_decode_encoded_audio_to_pcm24k, bytes(mp3))
    even_len = len(pcm) - (len(pcm) % 2)
    if even_len <= 0:
        raise TtsProviderError("edge_empty_pcm")
    for idx in range(0, even_len, PCM_CHUNK_BYTES):
        yield pcm[idx : idx + PCM_CHUNK_BYTES]


async def test_tts_connection(
    cfg: TtsConfig, persona_id: str = "warm_friend"
) -> tuple[bool, int, str]:
    """Verify configured TTS provider latency and audio output."""
    from core.llm_client import LlmClientError, OpenAICompatibleLlmClient, load_llm_config

    start = time.monotonic()
    _, profile = resolve_voice_profile(persona_id, persona_id=persona_id)
    sample_text = "你好，引路人语音测试正常。"
    try:
        validate_tts_config(cfg)
        if cfg.provider == "local":
            return True, round((time.monotonic() - start) * 1000), "当前设为本地离线语音"

        llm_cfg = load_llm_config()
        engine = active_tts_engine_info(cfg, has_llm_key=can_auto_deepseek(llm_cfg))["active_engine"]
        size = 0
        if engine == "doubao":
            async with aiohttp.ClientSession(connector=http_connector()) as session:
                async for chunk in synthesize_doubao(session, cfg, sample_text, profile):
                    size += len(chunk)
            speaker = cfg.custom_voice_for(profile.id) or profile.doubao_speaker_name
            label = f"豆包 2.0 连接成功（{speaker}）"
        elif engine == "openai_compat":
            async with aiohttp.ClientSession(connector=http_connector()) as session:
                async for chunk in synthesize_openai_compat(session, cfg, sample_text, profile):
                    size += len(chunk)
            voice_name = cfg.custom_voice_for(profile.id) or profile.openai_voice
            label = f"自定义兼容接口连接成功（{cfg.openai_model} · {voice_name}）"
        elif engine == "deepseek":
            client = OpenAICompatibleLlmClient(llm_cfg, tts_config=TtsConfig(provider="deepseek"))
            try:
                async for chunk in client._cloud_pcm(sample_text, profile.deepseek_voice):
                    size += len(chunk)
            finally:
                await client.aclose()
            label = f"DeepSeek 高速语音正常（{profile.deepseek_voice}）"
        else:
            async for chunk in synthesize_edge(sample_text, profile):
                size += len(chunk)
            label = f"Edge 神经语音正常（{profile.edge_voice_name}）"
        ms = round((time.monotonic() - start) * 1000)
        return size > 0, ms, label if size > 0 else "未收到音频数据"
    except (ValueError, TtsProviderError, aiohttp.ClientError, TimeoutError, OSError, LlmClientError) as exc:
        ms = round((time.monotonic() - start) * 1000)
        msg = str(exc)
        if "401" in msg or "403" in msg:
            hint = "鉴权失败，请检查密钥 / AppID / Token"
        elif "404" in msg:
            hint = "接口地址不存在，请检查 Endpoint"
        elif "429" in msg:
            hint = "请求限流或额度不足"
        else:
            hint = "语音连接或解码失败，请检查语音服务配置"
        return False, ms, hint


_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-tts")


def _render(text, voice_id, cancelled):
    if sys.platform != "win32":
        raise RuntimeError("Local speech requires Windows or a configured TTS service")
    import comtypes
    from comtypes.client import CreateObject

    comtypes.CoInitialize()
    try:
        voice = CreateObject("SAPI.SpVoice", dynamic=True)
        stream = CreateObject("SAPI.SpMemoryStream", dynamic=True)
        stream.Format.Type = 26  # SAFT24kHz16BitMono
        tokens = voice.GetVoices()
        for index in range(tokens.Count):
            token = tokens.Item(index)
            if (
                voice_id != "default"
                and voice_id.lower() in token.GetDescription().lower()
            ) or (
                voice_id == "default"
                and "804" in token.GetAttribute("Language").lower()
            ):
                voice.Voice = token
                break
        voice.AudioOutputStream = stream
        voice.Speak(text, 1 | 16)  # async, never interpret input as XML
        while not voice.WaitUntilDone(10):
            if cancelled.is_set():
                voice.Speak("", 3)
                return b""
        return bytes(stream.GetData())
    finally:
        comtypes.CoUninitialize()


async def synthesize_local(text, voice_id="default"):
    cancelled = threading.Event()
    try:
        pcm = await asyncio.get_running_loop().run_in_executor(
            _worker, _render, text, voice_id, cancelled
        )
        for index in range(0, len(pcm), PCM_CHUNK_BYTES):
            yield pcm[index : index + PCM_CHUNK_BYTES]
    finally:
        cancelled.set()
