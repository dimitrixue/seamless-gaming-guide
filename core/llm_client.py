from __future__ import annotations
from contextlib import asynccontextmanager
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Literal

import aiohttp
from dotenv import load_dotenv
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
    if resolved_env.is_file():
        load_dotenv(resolved_env, override=False)

    api_key = (os.getenv("DEEPSEEK_API_KEY") or "").strip() or None
    base_url = (os.getenv("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").strip()
    model = (os.getenv("DEEPSEEK_MODEL") or "deepseek-flash").strip()
    raw_effort = (os.getenv("DEEPSEEK_REASONING_EFFORT") or "low").strip().lower()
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


class OpenAICompatibleLlmClient:
    """Async OpenAI-compatible chat/vision client backed by aiohttp."""

    def __init__(self, config: LlmConfig | None = None) -> None:
        self.config = config or load_llm_config()

        self._session: aiohttp.ClientSession | None = None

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
        return bool(self.config.api_key)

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
        if not self.is_configured:
            raise LlmClientError("tts_not_configured")
        base = self.config.base_url.rstrip("/").removesuffix("/v1")
        headers = {"Authorization": f"Bearer {self.config.api_key}"}
        payload = {"text": text, "voice_id": voice_id, "format": "pcm"}
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=25)
        async with self._http().post(f"{base}/v1/tools/tts", headers=headers, json=payload, timeout=timeout) as response:
            response.raise_for_status()
            if not (response.content_type.startswith("audio/") or response.content_type == "application/octet-stream"):
                raise LlmClientError("unexpected_audio_format")
            async for chunk in response.content.iter_chunked(1920):
                yield chunk

    async def chat_stream(self, messages, *, max_tokens=160):
        if not self.is_configured:
            raise LlmClientError("llm_not_configured")
        payload = dict(model=self.config.model, messages=messages, max_tokens=max_tokens,
                       temperature=self.config.temperature, stream=True, thinking={"type": "disabled"})
        endpoint = self.config.base_url.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {self.config.api_key}", "Accept": "text/event-stream"}
        timeout = aiohttp.ClientTimeout(total=20, sock_read=8)
        async with self._post_with_retry(self._http(), endpoint, headers, payload, timeout=timeout) as resp:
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
        if not self.config.api_key:
            raise LlmClientError("DEEPSEEK_API_KEY is not configured")

        endpoint = self.config.base_url.rstrip("/") + "/chat/completions"
        effort = reasoning_effort if reasoning_effort is not None else self.config.reasoning_effort
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "max_tokens": max_tokens or self.config.max_tokens,
            "temperature": self.config.temperature if temperature is None else temperature,
        }
        if response_format is not None:
            payload["response_format"] = response_format
        if fast:
            payload["thinking"] = {"type": "disabled"}
        elif effort:
            payload["reasoning_effort"] = effort

        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }

        t0 = time.perf_counter()
        try:
            async with self._post_with_retry(self._http(), endpoint, headers, payload) as resp:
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
            parts = [str(part.get("text", "")) for part in content if isinstance(part, dict)]
            content = "".join(parts)

        usage = data.get("usage") or {}
        comp_details = usage.get("completion_tokens_details") or {}
        return LlmResponse(
            content=str(content),
            reasoning_content=message.get("reasoning_content"),
            model=str(data.get("model") or self.config.model),
            latency_ms=latency_ms,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            reasoning_tokens=int(comp_details.get("reasoning_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
        )

    @asynccontextmanager
    async def _post_with_retry(self, session, endpoint, headers, payload, *, timeout=None):
        timeout = timeout or session.timeout
        for attempt in range(2):
            async with session.post(endpoint, json=payload, headers=headers, timeout=timeout) as resp:
                if resp.status < 400:
                    yield resp
                    return
                detail = await resp.text()
                optional = {"thinking", "reasoning_effort"}.intersection(payload)
                if attempt == 0 and resp.status == 400 and optional:
                    payload = {k: v for k, v in payload.items() if k not in optional}
                    continue
                raise LlmClientError(f"HTTP {resp.status}: {detail[:400]}")
