"""``LLMProvider``: one request in, text and token usage out.

Another vendor is added by implementing :meth:`LLMProvider.request` and
:meth:`LLMProvider.parse` and registering it in :data:`PROVIDERS`.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from envup.errors import EnvUpError
from envup.llm.config import LLMConfig
from envup.llm.redact import redact

TIMEOUT = httpx.Timeout(600.0, connect=20.0)
RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}
RETRIES = 2
MAX_OUTPUT_TOKENS = 16000
ANTHROPIC_VERSION = "2026-10-21"
# Models for which the API can retry a declined request on another model.
FALLBACK_MODELS = (
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
    "claude-fable-5-2",
    "claude-fable-5-1",
)


@dataclass
class Completion:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0


class LLMProvider(ABC):
    def __init__(
        self,
        config: LLMConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.config = config
        self._transport = transport
        self._sleep = sleep

    @abstractmethod
    def request(self, system: str, user: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        """``(url, headers, json body)``."""

    @abstractmethod
    def parse(self, data: dict[str, Any]) -> Completion:
        """Turn a successful response body into a :class:`Completion`."""

    def adjust(self, body: dict[str, Any], error_text: str) -> bool:
        """Drop an optional field the endpoint rejected; return True to resend."""
        return False

    def complete(self, system: str, user: str) -> Completion:
        url, headers, body = self.request(system, user)
        attempt = 0
        with httpx.Client(transport=self._transport, timeout=TIMEOUT) as client:
            while True:
                try:
                    response = client.post(url, headers=headers, json=body)
                except httpx.HTTPError as error:
                    if attempt >= RETRIES:
                        raise EnvUpError(
                            "llm_unavailable", detail=type(error).__name__
                        ) from error
                    attempt += 1
                    self._sleep(2.0**attempt)
                    continue
                if response.status_code == 200:
                    break
                detail = self._detail(response)
                if response.status_code == 400 and self.adjust(body, detail):
                    continue
                if response.status_code in RETRY_STATUS and attempt < RETRIES:
                    attempt += 1
                    self._sleep(2.0**attempt)
                    continue
                raise self._error(response.status_code, detail)
        try:
            data = response.json()
            return self.parse(data)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            raise EnvUpError("llm_bad_response", detail=type(error).__name__) from error

    def _detail(self, response: httpx.Response) -> str:
        text = redact(response.text[:600]).replace(self.config.api_key, "[REDACTED]")
        return " ".join(text.split())[:300]

    @staticmethod
    def _error(status: int, detail: str) -> EnvUpError:
        if status in (401, 403):
            return EnvUpError("llm_auth", status=status, detail=detail)
        if status == 404:
            return EnvUpError("llm_not_found", status=status, detail=detail)
        if status in RETRY_STATUS:
            return EnvUpError("llm_unavailable", detail=f"HTTP {status} {detail}")
        return EnvUpError("llm_rejected", status=status, detail=detail)


class OpenAICompatibleProvider(LLMProvider):
    """The ``/chat/completions`` API of OpenAI and compatible relays."""

    def request(self, system: str, user: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        return (
            f"{self.config.base_url}/chat/completions",
            {"Authorization": f"Bearer {self.config.api_key}"},
            {
                "model": self.config.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "response_format": {"type": "json_object"},
            },
        )

    def adjust(self, body: dict[str, Any], error_text: str) -> bool:
        if "response_format" in body and "response_format" in error_text:
            del body["response_format"]
            return True
        return False

    def parse(self, data: dict[str, Any]) -> Completion:
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise EnvUpError("llm_truncated")
        usage = data.get("usage") or {}
        return Completion(
            text=choice["message"]["content"] or "",
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
        )


class AnthropicProvider(LLMProvider):
    """Anthropic's native Messages API."""

    def request(self, system: str, user: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        base = self.config.base_url
        url = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
        headers = {"x-api-key": self.config.api_key, "anthropic-version": ANTHROPIC_VERSION}
        body: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        # Only the official endpoint is known to accept server side fallbacks.
        official = base.startswith("https://api.anthropic.com")
        if official and self.config.model in FALLBACK_MODELS:
            headers["anthropic-beta"] = "server-side-fallback-2026-07-01"
            body["fallbacks"] = "default"
        return url, headers, body

    def parse(self, data: dict[str, Any]) -> Completion:
        reason = data.get("stop_reason")
        if reason == "refusal":
            raise EnvUpError("llm_refused")
        if reason == "max_tokens":
            raise EnvUpError("llm_truncated")
        # Thinking blocks may precede the answer; only text blocks matter.
        text = "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
        usage = data.get("usage") or {}
        input_tokens = sum(
            int(usage.get(key) or 0)
            for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        return Completion(text, input_tokens, int(usage.get("output_tokens") or 0))


PROVIDERS: dict[str, type[LLMProvider]] = {
    "openai": OpenAICompatibleProvider,
    "anthropic": AnthropicProvider,
}


def create_provider(config: LLMConfig, **kwargs: Any) -> LLMProvider:
    return PROVIDERS[config.provider](config, **kwargs)
