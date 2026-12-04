"""A minimal chat client for OpenAI-compatible endpoints.

Written against the wire format rather than a vendor SDK so that one code path covers
hosted models and a local Ollama server. The assistant message is kept exactly as the
provider returned it and echoed back unchanged on the next turn, because some
providers attach opaque fields to tool calls that must round-trip.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx


class ProviderError(RuntimeError):
    """The model endpoint failed. This is a harness problem, not an agent outcome."""


@dataclass(frozen=True, slots=True)
class Provider:
    base_url: str
    key_env: str | None
    extra_body: dict[str, Any] = field(default_factory=dict)


PROVIDERS: dict[str, Provider] = {
    "gemini": Provider("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "openai": Provider("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "groq": Provider("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "openrouter": Provider("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "ollama": Provider("http://localhost:11434/v1", None),
}


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True, slots=True)
class ChatTurn:
    message: dict[str, Any]
    content: str
    tool_calls: tuple[ToolCall, ...]
    prompt_tokens: int
    completion_tokens: int


def load_env(start: Path | None = None) -> None:
    """Load ``KEY=value`` pairs from a .env in this directory or its parent."""
    here = start or Path.cwd()
    for candidate in (here / ".env", here.parent / ".env"):
        if not candidate.is_file():
            continue
        for line in candidate.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


class ChatClient:
    def __init__(
        self,
        spec: str,
        *,
        min_interval_s: float = 0.0,
        timeout_s: float = 180.0,
        max_attempts: int = 6,
    ) -> None:
        provider_name, _, model = spec.partition(":")
        if provider_name not in PROVIDERS or not model:
            known = ", ".join(sorted(PROVIDERS))
            raise ValueError(f"model must look like '<provider>:<model>' with provider in: {known}")
        self.spec = spec
        self.model = model
        self._provider = PROVIDERS[provider_name]
        self._min_interval_s = min_interval_s
        self._max_attempts = max_attempts
        self._last_call = 0.0
        headers = {}
        if self._provider.key_env:
            key = os.environ.get(self._provider.key_env)
            if not key:
                raise ProviderError(f"{self._provider.key_env} is not set")
            headers["Authorization"] = f"Bearer {key}"
        self._http = httpx.Client(
            base_url=self._provider.base_url, headers=headers, timeout=timeout_s
        )

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ChatTurn:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "temperature": 0,
            **self._provider.extra_body,
        }
        delay = 2.0
        for attempt in range(1, self._max_attempts + 1):
            wait = self._min_interval_s - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()
            try:
                response = self._http.post("/chat/completions", json=body)
            except httpx.HTTPError as exc:
                if attempt == self._max_attempts:
                    raise ProviderError(f"request failed: {exc}") from exc
                time.sleep(delay)
                delay = min(delay * 2, 60.0)
                continue
            if response.status_code == 200:
                return _parse(response.json())
            if response.status_code in (429, 500, 502, 503, 504) and attempt < self._max_attempts:
                retry_after = response.headers.get("retry-after")
                time.sleep(float(retry_after) if retry_after else delay)
                delay = min(delay * 2, 60.0)
                continue
            raise ProviderError(f"HTTP {response.status_code}: {response.text[:300]}")
        raise ProviderError("retries exhausted")  # pragma: no cover

    def close(self) -> None:
        self._http.close()


def _parse(payload: dict[str, Any]) -> ChatTurn:
    try:
        message = payload["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError(f"unexpected response shape: {str(payload)[:300]}") from exc
    calls = tuple(
        ToolCall(
            id=str(call.get("id") or f"call_{index}"),
            name=str(call["function"]["name"]),
            arguments=str(call["function"].get("arguments") or "{}"),
        )
        for index, call in enumerate(message.get("tool_calls") or [])
    )
    usage = payload.get("usage") or {}
    return ChatTurn(
        message=message,
        content=str(message.get("content") or ""),
        tool_calls=calls,
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
    )
