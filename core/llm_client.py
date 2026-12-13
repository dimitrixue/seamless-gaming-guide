from __future__ import annotations

import os
from pathlib import Path
import time
from typing import Any, Literal

import aiohttp
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict


REPO_ROOT = Path(__file__).resolve().parent.parent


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

    @property
    def is_configured(self) -> bool:
        return bool(self.config.api_key)

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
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
        if effort:
            payload["reasoning_effort"] = effort

        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=self.config.timeout_sec)

        t0 = time.perf_counter()
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                data = await self._post_with_retry(session, endpoint, headers, payload)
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

    async def _post_with_retry(
        self,
        session: aiohttp.ClientSession,
        endpoint: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        async with session.post(endpoint, json=payload, headers=headers) as resp:
            if resp.status == 400 and "reasoning_effort" in payload:
                body_text = await resp.text()
                if "reasoning_effort" in body_text.lower():
                    retry_payload = {k: v for k, v in payload.items() if k != "reasoning_effort"}
                    async with session.post(endpoint, json=retry_payload, headers=headers) as retry_resp:
                        if retry_resp.status >= 400:
                            retry_err = await retry_resp.text()
                            raise LlmClientError(f"HTTP {retry_resp.status}: {retry_err[:400]}")
                        return await retry_resp.json()
                raise LlmClientError(f"HTTP 400: {body_text[:400]}")

            if resp.status >= 400:
                err_text = await resp.text()
                raise LlmClientError(f"HTTP {resp.status}: {err_text[:400]}")

            return await resp.json()
