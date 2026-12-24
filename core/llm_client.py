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


async def test_connection(config):
    start = time.monotonic()
    try:
        validate_endpoint(config)
        headers = (
            {"Authorization": "Bearer " + config.api_key} if config.api_key else {}
        )
        async with aiohttp.ClientSession(
            connector=http_connector(), timeout=aiohttp.ClientTimeout(total=12)
        ) as session:
            async with session.post(
                config.base_url.rstrip("/") + "/chat/completions",
                headers=headers,
                json={
                    "model": config.model,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 8,
                },
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    message = {
                        401: "密钥无效",
                        403: "无权限",
                        404: "检查地址和模型",
                        429: "限流或额度不足",
                    }.get(response.status, "检查服务与模型")
                    return (
                        False,
                        round((time.monotonic() - start) * 1000),
                        f"HTTP {response.status} · {message}",
                    )
                ok = bool((await response.json()).get("choices"))
                return (
                    ok,
                    round((time.monotonic() - start) * 1000),
                    "连接成功" if ok else "缺少对话响应",
                )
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

    def __init__(self, config: LlmConfig | None = None) -> None:
        self._follow_env = config is None
        self._config = config or load_llm_config()
        self._stamp = self._mtime()

        self._session: aiohttp.ClientSession | None = None

    @staticmethod
    def _mtime():
        try:
            return (REPO_ROOT / ".env").stat().st_mtime_ns
        except OSError:
            return None

    @property
    def config(self):
        if self._follow_env:
            stamp = self._mtime()
            if stamp != self._stamp:
                self._config = load_llm_config()
                self._stamp = stamp
        return self._config

    @config.setter
    def config(self, value):
        self._follow_env = False
        self._config = value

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

    async def synthesize(self, text: str, voice_id: str):
        """Fall back only before first audio, never repeat partial speech."""
        import sys
        from contextlib import aclosing
        from core.voice_tts import synthesize_local

        started = False
        try:
            async with aclosing(self._cloud_pcm(text, voice_id)) as stream:
                async for chunk in stream:
                    if chunk:
                        started = True
                        yield chunk
            if started:
                return
            raise LlmClientError("empty_audio")
        except (LlmClientError, aiohttp.ClientError, TimeoutError, OSError):
            if started or sys.platform != "win32":
                raise
        async with aclosing(synthesize_local(text)) as stream:
            async for chunk in stream:
                yield chunk

    async def _cloud_pcm(self, text: str, voice_id: str):
        """Stream mono 24 kHz signed 16-bit PCM. Never play an API error body."""
        cfg = self.config
        if not cfg.api_key or voice_id == "local":
            raise LlmClientError("tts_not_configured")
        base = cfg.base_url.rstrip("/").removesuffix("/v1")
        headers = {"Authorization": f"Bearer {cfg.api_key}"}
        payload = {"text": text, "voice_id": voice_id, "format": "pcm"}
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
        for attempt in range(2):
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
                optional = {"thinking", "reasoning_effort"}.intersection(payload)
                if attempt == 0 and resp.status == 400 and optional:
                    payload = {k: v for k, v in payload.items() if k not in optional}
                    continue
                raise LlmClientError(f"HTTP {resp.status}: {detail[:400]}")
