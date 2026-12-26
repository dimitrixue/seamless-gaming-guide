from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, AsyncIterator, Literal

import aiohttp
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict


REPO_ROOT = Path(__file__).resolve().parent.parent


class LlmClientError(RuntimeError):
    """Raised when an upstream LLM/VLM request fails."""


# The command is constant. Untrusted model text is only ever read from stdin.
_WINDOWS_SPEECH = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
$audio = New-Object System.IO.MemoryStream
try {
    $reader = New-Object IO.StreamReader([Console]::OpenStandardInput(), [Text.Encoding]::UTF8)
    $text = $reader.ReadToEnd()
    if ($text -match '[\u3400-\u9fff]') {
        foreach ($v in $speaker.GetInstalledVoices()) {
            if ($v.Enabled -and $v.VoiceInfo.Culture.Name -like 'zh-*') {
                $speaker.SelectVoice($v.VoiceInfo.Name)
                break
            }
        }
    }
    $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(24000, 16, 1)
    $speaker.SetOutputToAudioStream($audio, $format)
    $speaker.Speak($text)
    $audio.WriteTo([Console]::OpenStandardOutput())
} finally {
    $speaker.Dispose()
    $audio.Dispose()
}
"""


def _synthesize_windows_pcm(text: str) -> bytes:
    """Render raw 24 kHz mono signed 16-bit PCM, without playing on the server."""
    if sys.platform != "win32":
        raise LlmClientError("本地语音合成需要 Windows System.Speech")
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_SPEECH],
            input=text.encode("utf-8"), capture_output=True, timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LlmClientError(f"Windows 语音合成启动失败或超时: {exc}") from exc
    pcm = result.stdout
    if result.returncode or not pcm or len(pcm) % 2 or not any(pcm):
        raise LlmClientError("Windows 语音合成未返回有效 PCM，请检查系统语音包")
    return pcm


class LlmConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: str | None = None
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-flash"
    reasoning_effort: Literal["low", "high", "max"] | None = "low"
    max_tokens: int = 3072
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
        self._sessions: dict[asyncio.AbstractEventLoop, aiohttp.ClientSession] = {}

    @property
    def is_configured(self) -> bool:
        return bool(self.config.api_key)

    def _get_session(self) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        stale = [lp for lp, sess in self._sessions.items() if lp.is_closed() or sess.closed]
        for lp in stale:
            self._sessions.pop(lp, None)
        session = self._sessions.get(loop)
        if session is None or session.closed:
            timeout = aiohttp.ClientTimeout(total=self.config.timeout_sec)
            session = aiohttp.ClientSession(timeout=timeout)
            self._sessions[loop] = session
        return session

    async def aclose(self) -> None:
        sessions = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            if not session.closed:
                await session.close()

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }

    def _tts_endpoint(self) -> str:
        base = self.config.base_url.rstrip("/")
        if base.endswith("/v1"):
            return base + "/tools/tts"
        return base + "/v1/tools/tts"

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        fast: bool = False,
    ) -> LlmResponse:
        if not self.config.api_key:
            raise LlmClientError("DEEPSEEK_API_KEY is not configured")

        endpoint = self.config.base_url.rstrip("/") + "/chat/completions"
        effort = None if fast else (reasoning_effort if reasoning_effort is not None else self.config.reasoning_effort)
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

        headers = self._auth_headers()
        timeout = aiohttp.ClientTimeout(total=self.config.timeout_sec)

        t0 = time.perf_counter()
        try:
            session = self._get_session()
            data = await self._post_with_retry(session, endpoint, headers, payload, timeout=timeout)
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

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        fast: bool = True,
    ) -> AsyncIterator[str]:
        if not self.config.api_key:
            raise LlmClientError("DEEPSEEK_API_KEY is not configured")

        endpoint = self.config.base_url.rstrip("/") + "/chat/completions"
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "max_tokens": max_tokens or 320,
            "temperature": self.config.temperature if temperature is None else temperature,
            "stream": True,
        }
        if fast:
            payload["thinking"] = {"type": "disabled"}
        elif self.config.reasoning_effort:
            payload["reasoning_effort"] = self.config.reasoning_effort

        headers = self._auth_headers()
        timeout = aiohttp.ClientTimeout(total=self.config.timeout_sec)
        session = self._get_session()
        try:
            async with session.post(endpoint, json=payload, headers=headers, timeout=timeout) as resp:
                if resp.status == 400 and "thinking" in payload:
                    body_text = await resp.text()
                    if "thinking" in body_text.lower():
                        retry_payload = {k: v for k, v in payload.items() if k != "thinking"}
                        async with session.post(endpoint, json=retry_payload, headers=headers, timeout=timeout) as retry_resp:
                            if retry_resp.status >= 400:
                                retry_err = await retry_resp.text()
                                raise LlmClientError(f"HTTP {retry_resp.status}: {retry_err[:400]}")
                            async for delta in self._iter_sse_deltas(retry_resp):
                                yield delta
                        return
                    raise LlmClientError(f"HTTP 400: {body_text[:400]}")
                if resp.status >= 400:
                    err_text = await resp.text()
                    raise LlmClientError(f"HTTP {resp.status}: {err_text[:400]}")
                async for delta in self._iter_sse_deltas(resp):
                    yield delta
        except LlmClientError:
            raise
        except Exception as exc:
            raise LlmClientError(f"LLM stream failed: {exc}") from exc

    @staticmethod
    async def _iter_sse_deltas(resp: aiohttp.ClientResponse) -> AsyncIterator[str]:
        buf = b""
        async for chunk in resp.content.iter_any():
            buf += chunk
            while b"\n" in buf:
                line_bytes, buf = buf.split(b"\n", 1)
                line = line_bytes.decode("utf-8", errors="ignore").strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str:
                    continue
                if data_str == "[DONE]":
                    return
                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                choices = event.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    yield piece
                elif isinstance(piece, list):
                    txt = "".join(str(p.get("text", "")) for p in piece if isinstance(p, dict))
                    if txt:
                        yield txt

    async def synthesize(self, text: str, voice_id: str = "stella") -> AsyncIterator[bytes]:
        cleaned = text.strip()
        if not cleaned:
            return
        if voice_id != "local":
            started = False
            try:
                async for chunk in self._synthesize_remote(cleaned, voice_id):
                    if chunk:
                        started = True
                        yield chunk
                if not started:
                    raise LlmClientError("TTS returned no audio")
                return
            except LlmClientError:
                # Never repeat a sentence after streaming part of it.
                if started or sys.platform != "win32":
                    raise
        yield await asyncio.to_thread(_synthesize_windows_pcm, cleaned)

    async def _synthesize_remote(self, cleaned: str, voice_id: str) -> AsyncIterator[bytes]:
        if not self.config.api_key:
            raise LlmClientError("DEEPSEEK_API_KEY is not configured")
        endpoint = self._tts_endpoint()
        payload = {
            "text": cleaned,
            "voice_id": voice_id,
            "format": "pcm",
            "sample_rate": 24000,
        }
        headers = self._auth_headers()
        timeout = aiohttp.ClientTimeout(total=min(self.config.timeout_sec, 8.0))
        session = self._get_session()
        header_buf = b""
        checked_wav = False
        try:
            async with session.post(endpoint, json=payload, headers=headers, timeout=timeout) as resp:
                if resp.status >= 400:
                    err_text = await resp.text()
                    raise LlmClientError(f"TTS HTTP {resp.status}: {err_text[:400]}")
                if resp.content_type.startswith("text/") or "json" in resp.content_type:
                    raise LlmClientError(f"TTS returned {resp.content_type} instead of audio")
                async for chunk in resp.content.iter_chunked(1920):
                    if not chunk:
                        continue
                    if not checked_wav:
                        header_buf += chunk
                        if len(header_buf) < 44 and header_buf[:4].startswith(b"R"):
                            continue
                        checked_wav = True
                        if header_buf.startswith(b"RIFF") and b"WAVE" in header_buf[:16]:
                            data_pos = header_buf.find(b"data")
                            if data_pos != -1 and len(header_buf) >= data_pos + 8:
                                out = header_buf[data_pos + 8 :]
                            else:
                                out = header_buf[44:] if len(header_buf) > 44 else b""
                        else:
                            out = header_buf
                        header_buf = b""
                        if out:
                            yield out
                    else:
                        yield chunk
                if header_buf:
                    yield header_buf
        except LlmClientError:
            raise
        except Exception as exc:
            raise LlmClientError(f"TTS request failed: {exc}") from exc

    async def _post_with_retry(
        self,
        session: aiohttp.ClientSession,
        endpoint: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        *,
        timeout: aiohttp.ClientTimeout | None = None,
    ) -> dict[str, Any]:
        async with session.post(endpoint, json=payload, headers=headers, timeout=timeout) as resp:
            if resp.status == 400 and ("reasoning_effort" in payload or "thinking" in payload):
                body_text = await resp.text()
                lower = body_text.lower()
                retry_payload = None
                if "thinking" in payload and "thinking" in lower:
                    retry_payload = {k: v for k, v in payload.items() if k != "thinking"}
                elif "reasoning_effort" in payload and "reasoning_effort" in lower:
                    retry_payload = {k: v for k, v in payload.items() if k != "reasoning_effort"}
                if retry_payload is not None:
                    async with session.post(endpoint, json=retry_payload, headers=headers, timeout=timeout) as retry_resp:
                        if retry_resp.status >= 400:
                            retry_err = await retry_resp.text()
                            raise LlmClientError(f"HTTP {retry_resp.status}: {retry_err[:400]}")
                        return await retry_resp.json()
                raise LlmClientError(f"HTTP 400: {body_text[:400]}")

            if resp.status >= 400:
                err_text = await resp.text()
                raise LlmClientError(f"HTTP {resp.status}: {err_text[:400]}")

            return await resp.json()
