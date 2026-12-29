from __future__ import annotations
from contextlib import asynccontextmanager
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Literal

import aiohttp
from dotenv import dotenv_values
from contextvars import ContextVar
from hashlib import sha256
from urllib.parse import urlsplit
from core.companion_config import atomic_text
from pydantic import BaseModel, ConfigDict

from core.runtime_paths import ROOT
from core.http_client import http_connector

REPO_ROOT = ROOT


def extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("LLM output did not contain a valid JSON object")
        parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("Extracted JSON root must be an object")
    return parsed


# Each SpeechPipeline producer runs in its own task, even for simultaneous sentences.
tts_used_fallback = ContextVar("tts_used_fallback", default=False)


class LlmClientError(RuntimeError):
    """Raised when an upstream LLM/VLM request fails."""


class LlmConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: str | None = None
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-flash"
    reasoning_effort: Literal["low", "high", "max"] | None = "low"
    max_tokens: int = 1536
    temperature: float = 0.2
    timeout_sec: float = 45.0


class LlmResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str
    reasoning_content: str | None = None
    model: str
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0


def load_llm_config(env_path: Path | None = None) -> LlmConfig:
    """Load LLM configuration from .env and process environment variables."""
    resolved_env = env_path or (REPO_ROOT / ".env")
    raw = (
        dotenv_values(resolved_env, interpolate=False) if resolved_env.is_file() else {}
    )

    def setting(name, default=None):
        return raw.get(name, os.getenv(name, default))

    api_key = (setting("DEEPSEEK_API_KEY") or "").strip() or None
    base_url = (setting("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").strip()
    model = (setting("DEEPSEEK_MODEL") or "deepseek-flash").strip()
    raw_effort = (setting("DEEPSEEK_REASONING_EFFORT") or "low").strip().lower()
    effort: Literal["low", "high", "max"] | None
    if raw_effort in ("low", "high", "max"):
        effort = raw_effort  # type: ignore[assignment]
    elif raw_effort in ("none", "off", ""):
        effort = None
    else:
        effort = "low"

    return LlmConfig(
        api_key=api_key,
        base_url=base_url,
        model=model,
        reasoning_effort=effort,
    )


def validate_endpoint(config):
    url = urlsplit(config.base_url)
    if url.port == 0 or any(ch.isspace() or ch == chr(92) for ch in config.base_url):
        raise ValueError("服务地址格式无效。")
    if (
        not url.hostname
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
        raise ValueError(
            "请使用 HTTPS 服务地址或本机 HTTP 地址，不要包含密钥、查询参数或用户名。"
        )
    if not config.model.strip() or any(
        any(ch in v for ch in "\r\n\0")
        for v in (config.model, config.base_url, config.api_key or "")
    ):
        raise ValueError("请检查模型名和配置中的换行符。")
    if not config.api_key and url.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("请填写 API Key，或选择本地模式。")
    return config


def save_llm_config(config, path=None):
    validate_endpoint(config)
    target = path or REPO_ROOT / ".env"
    fields = {
        "DEEPSEEK_API_KEY": config.api_key or "",
        "DEEPSEEK_BASE_URL": config.base_url,
        "DEEPSEEK_MODEL": config.model,
        "DEEPSEEK_REASONING_EFFORT": config.reasoning_effort or "off",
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


def _apply_400_compat_fallback(
    payload: dict[str, Any], detail: str
) -> dict[str, Any] | None:
    """Adapt rejected parameters without changing the caller's request."""
    updated = payload.copy()
    detail_lower = (detail or "").lower()
    rejected = any(
        token in detail_lower for token in ("unsupported", "not supported", "invalid", "unknown")
    )
    if "max_tokens" in payload and (
        "max_completion_tokens" in detail_lower or ("max_tokens" in detail_lower and rejected)
    ):
        updated["max_completion_tokens"] = updated.pop("max_tokens")
    if "temperature" in payload and "temperature" in detail_lower and (
        rejected or "only the default" in detail_lower or "deprecated" in detail_lower
    ):
        updated.pop("temperature")

    # Keep the legacy retry for providers that return an opaque 400.
    optional = ("thinking", "reasoning_effort")
    if updated == payload or any(key in detail_lower for key in optional):
        for key in optional:
            updated.pop(key, None)
    return updated if updated != payload else None


async def test_connection(config):
    start = time.monotonic()
    try:
        validate_endpoint(config)
        headers = (
            {"Authorization": "Bearer " + config.api_key} if config.api_key else {}
        )
        endpoint = config.base_url.rstrip("/") + "/chat/completions"
        payload = {
            "model": config.model,
            "messages": [{"role": "user", "content": "Hi"}],
            "max_tokens": 8,
        }
        async with aiohttp.ClientSession(
            connector=http_connector(), timeout=aiohttp.ClientTimeout(total=12)
        ) as session:
            for attempt in range(2):
                async with session.post(
                    endpoint, headers=headers, json=payload, allow_redirects=False
                ) as response:
                    status = response.status
                    if status == 400 and attempt == 0:
                        retry = _apply_400_compat_fallback(payload, await response.text())
                        if retry is not None:
                            retry["max_completion_tokens"] = max(16, retry["max_completion_tokens"])
                            payload = retry
                            continue
                    if status == 200:
                        ok = bool((await response.json()).get("choices"))
                        message = "连接成功" if ok else "缺少对话响应"
                    else:
                        ok = False
                        reason = {
                            401: "密钥无效",
                            403: "无权限",
                            404: "检查地址和模型",
                            429: "限流或额度不足",
                        }.get(status, "检查服务与模型")
                        message = f"HTTP {status} · {reason}"
                    return ok, round((time.monotonic() - start) * 1000), message
    except (
        ValueError,
        AttributeError,
        aiohttp.ClientError,
        TimeoutError,
        OSError,
    ) as exc:
        return (
            False,
            round((time.monotonic() - start) * 1000),
            "请检查配置或网络 · " + type(exc).__name__,
        )


class OpenAICompatibleLlmClient:
    """Async OpenAI-compatible chat/vision client backed by aiohttp."""

    def __init__(self, config: LlmConfig | None = None, tts_config: Any | None = None) -> None:
        from core.voice_tts import TtsConfig, load_tts_config

        self._follow_env = config is None
        self._follow_tts_env = config is None and tts_config is None
        self._stamp = self._mtime()
        self._config = config or load_llm_config()
        if tts_config is not None:
            self._tts_config = tts_config
        elif self._follow_tts_env:
            self._tts_config = load_tts_config()
        else:
            # An explicit chat endpoint alone is not an opt-in to its speech API.
            self._tts_config = TtsConfig(provider="auto")

        self._session: aiohttp.ClientSession | None = None

    @staticmethod
    def _mtime():
        try:
            return (REPO_ROOT / ".env").stat().st_mtime_ns
        except OSError:
            return None

    def _reload_env_if_needed(self) -> None:
        if not (self._follow_env or self._follow_tts_env):
            return
        stamp = self._mtime()
        if stamp != self._stamp:
            if self._follow_env:
                self._config = load_llm_config()
            if self._follow_tts_env:
                from core.voice_tts import load_tts_config

                self._tts_config = load_tts_config()
            self._stamp = stamp

    @property
    def config(self):
        self._reload_env_if_needed()
        return self._config

    @config.setter
    def config(self, value):
        self._follow_env = False
        self._config = value

    @property
    def tts_config(self):
        self._reload_env_if_needed()
        return self._tts_config

    @tts_config.setter
    def tts_config(self, value):
        self._follow_tts_env = False
        self._tts_config = value

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=http_connector(keepalive_timeout=60),
                timeout=aiohttp.ClientTimeout(total=self.config.timeout_sec),
            )
        return self._session

    async def aclose(self):
        if self._session is not None:
            await self._session.close()
            self._session = None

    @property
    def is_configured(self) -> bool:
        return self._configured(self.config)

    @staticmethod
    def _configured(cfg):
        return bool(cfg.api_key) or urlsplit(cfg.base_url).hostname in (
            "127.0.0.1",
            "localhost",
            "::1",
        )

    def tts_cache_namespace(self, voice_id: str, persona_id: str | None = None) -> str:
        from core.voice_tts import active_tts_engine_info, can_auto_deepseek, resolve_voice_profile

        if voice_id == "local":
            return "local"
        tcfg = self.tts_config
        engine = active_tts_engine_info(tcfg, has_llm_key=can_auto_deepseek(self.config))["active_engine"]
        eff, _ = resolve_voice_profile(voice_id, persona_id=persona_id)
        identity = (engine, eff, voice_id, tcfg.custom_voice_for(eff), tcfg.openai_endpoint,
                    tcfg.openai_model, tcfg.doubao_endpoint, tcfg.doubao_resource_id, self.config.base_url)
        return f"{engine}-{sha256(repr(identity).encode()).hexdigest()[:24]}"

    async def synthesize(self, text: str, voice_id: str, *, persona_id: str | None = None):
        """Speed-first streaming 24 kHz PCM synthesis.

        Priority in auto mode:
        1. Configured custom/paid TTS (Doubao 2.0 or OpenAI-compatible)
        2. DeepSeek fast streaming /v1/tools/tts (~0.9s) on DeepSeek hosts or explicit opt-in
        3. Edge-TTS 4-persona fallback (zero-key, avoids mechanical SAPI)
        4. Windows SAPI local offline voice (last resort)

        Fall back only before first audio byte, never repeat partial speech.
        """
        import sys
        from contextlib import aclosing
        from core.voice_tts import (
            TtsProviderError,
            can_auto_deepseek,
            resolve_voice_profile,
            synthesize_doubao,
            synthesize_edge,
            synthesize_local,
            synthesize_openai_compat,
        )

        tcfg = self.tts_config
        _, profile = resolve_voice_profile(voice_id, persona_id=persona_id)

        backends: list[str] = []
        if voice_id == "local" or tcfg.provider == "local":
            backends = ["local"]
        elif tcfg.provider == "legacy":
            backends = ["legacy", "local"]
        elif tcfg.provider == "deepseek":
            if self.config.api_key:
                backends.append("legacy")
            backends.extend(["edge", "local"])
        elif tcfg.provider == "edge":
            backends = ["edge", "local"]
        elif tcfg.provider == "doubao":
            if tcfg.doubao_configured:
                backends.append("doubao")
            if can_auto_deepseek(self.config):
                backends.append("legacy")
            backends.extend(["edge", "local"])
        elif tcfg.provider == "openai_compat":
            if tcfg.openai_configured:
                backends.append("openai_compat")
            if can_auto_deepseek(self.config):
                backends.append("legacy")
            backends.extend(["edge", "local"])
        else:
            # provider == "auto": Paid custom TTS -> DeepSeek fast (~0.9s) -> Edge -> SAPI
            if tcfg.doubao_configured:
                backends.append("doubao")
            elif tcfg.openai_configured:
                backends.append("openai_compat")
            if can_auto_deepseek(self.config):
                backends.append("legacy")
            backends.extend(["edge", "local"])

        tts_used_fallback.set(False)
        started = False
        last_exc: Exception | None = None
        for backend in backends:
            if backend == "local" and sys.platform != "win32":
                continue
            try:
                if backend == "doubao":
                    gen = synthesize_doubao(self._http(), tcfg, text, profile)
                elif backend == "openai_compat":
                    gen = synthesize_openai_compat(self._http(), tcfg, text, profile)
                elif backend == "edge":
                    gen = synthesize_edge(text, profile)
                elif backend == "legacy":
                    ds_voice = voice_id if voice_id in ("stella", "tide") else profile.deepseek_voice
                    gen = self._cloud_pcm(text, ds_voice)
                else:
                    gen = synthesize_local(text)
                async with aclosing(gen) as stream:
                    async for chunk in stream:
                        if chunk:
                            tts_used_fallback.set(backend != backends[0])
                            started = True
                            yield chunk
                if started:
                    return
                last_exc = LlmClientError("empty_audio")
            except (LlmClientError, TtsProviderError, aiohttp.ClientError, TimeoutError, OSError) as exc:
                if started:
                    raise
                last_exc = exc
                continue
        if last_exc is not None:
            raise last_exc
        raise LlmClientError("empty_audio")

    async def _cloud_pcm(self, text: str, voice_id: str):
        """Stream mono 24 kHz signed 16-bit PCM. Never play an API error body."""
        cfg = self.config
        if not cfg.api_key or voice_id == "local":
            raise LlmClientError("tts_not_configured")
        legacy_voice = (
            voice_id
            if voice_id in ("stella", "tide")
            else ("tide" if voice_id == "tactical_coach" else "stella")
        )
        base = cfg.base_url.rstrip("/").removesuffix("/v1")
        headers = {"Authorization": f"Bearer {cfg.api_key}"}
        payload = {"text": text, "voice_id": legacy_voice, "format": "pcm"}
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=25)
        async with self._http().post(
            f"{base}/v1/tools/tts",
            allow_redirects=False,
            headers=headers,
            json=payload,
            timeout=timeout,
        ) as response:
            response.raise_for_status()
            if not (
                response.content_type.startswith("audio/")
                or response.content_type == "application/octet-stream"
            ):
                raise LlmClientError("unexpected_audio_format")
            async for chunk in response.content.iter_chunked(1920):
                yield chunk

    async def chat_stream(self, messages, *, max_tokens=160):
        cfg = self.config
        if not self._configured(cfg):
            raise LlmClientError("llm_not_configured")
        payload = dict(
            model=cfg.model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=cfg.temperature,
            stream=True,
            thinking={"type": "disabled"},
        )
        endpoint = cfg.base_url.rstrip("/") + "/chat/completions"
        headers = {
            **({"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}),
            "Accept": "text/event-stream",
        }
        timeout = aiohttp.ClientTimeout(total=20, sock_read=8)
        async with self._post_with_retry(
            self._http(), endpoint, headers, payload, timeout=timeout
        ) as resp:
            # StreamReader iterates complete lines even across split UTF-8 packets.
            finished = False
            async for line in resp.content:
                if not line.startswith(b"data:"):
                    continue
                raw = line[5:].strip()
                if raw == b"[DONE]":
                    return
                if not raw:
                    continue
                event = json.loads(raw)
                if "error" in event:
                    raise LlmClientError("stream_error")
                choices = event.get("choices")
                if choices:
                    content = (choices[0].get("delta") or {}).get("content")
                    if isinstance(content, str) and content:
                        yield content
                    if choices[0].get("finish_reason"):
                        # Consume the SSE terminator for connection reuse.
                        finished = True
            if not finished:
                raise LlmClientError("stream ended without a completion marker")

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        fast: bool = False,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> LlmResponse:
        cfg = self.config
        if not self._configured(cfg):
            raise LlmClientError("DEEPSEEK_API_KEY is not configured")

        endpoint = cfg.base_url.rstrip("/") + "/chat/completions"
        effort = (
            reasoning_effort if reasoning_effort is not None else cfg.reasoning_effort
        )
        payload: dict[str, Any] = {
            "model": cfg.model,
            "messages": messages,
            "max_tokens": max_tokens or cfg.max_tokens,
            "temperature": cfg.temperature if temperature is None else temperature,
        }
        if response_format is not None:
            payload["response_format"] = response_format
        if fast:
            payload["thinking"] = {"type": "disabled"}
        elif effort:
            payload["reasoning_effort"] = effort

        headers = {
            **({"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}),
            "Content-Type": "application/json",
        }

        t0 = time.perf_counter()
        try:
            async with self._post_with_retry(
                self._http(), endpoint, headers, payload
            ) as resp:
                data = await resp.json()
        except LlmClientError:
            raise
        except Exception as exc:
            raise LlmClientError(f"LLM request failed: {exc}") from exc

        latency_ms = round((time.perf_counter() - t0) * 1000)
        choices = data.get("choices") or []
        if not choices:
            raise LlmClientError(f"LLM response contained no choices: {data}")

        message = choices[0].get("message") or {}
        content = message.get("content")
        if content is None:
            content = ""
        elif isinstance(content, list):
            parts = [
                str(part.get("text", "")) for part in content if isinstance(part, dict)
            ]
            content = "".join(parts)

        usage = data.get("usage") or {}
        comp_details = usage.get("completion_tokens_details") or {}
        return LlmResponse(
            content=str(content),
            reasoning_content=message.get("reasoning_content"),
            model=str(data.get("model") or cfg.model),
            latency_ms=latency_ms,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            reasoning_tokens=int(comp_details.get("reasoning_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
        )

    @asynccontextmanager
    async def _post_with_retry(
        self, session, endpoint, headers, payload, *, timeout=None
    ):
        timeout = timeout or session.timeout
        for attempt in range(3):
            async with session.post(
                endpoint,
                json=payload,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            ) as resp:
                if resp.status < 300:
                    yield resp
                    return
                detail = await resp.text()
                if resp.status == 400 and attempt < 2:
                    retry = _apply_400_compat_fallback(payload, detail)
                    if retry is not None:
                        payload = retry
                        continue
                raise LlmClientError(f"HTTP {resp.status}: {detail[:400]}")
