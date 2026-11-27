"""LLM settings from environment variables or ``~/.config/envup/config.toml``."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from envup.errors import EnvUpError

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on Python 3.10 only
    import tomli as tomllib

PROVIDERS = ("openai", "anthropic")
DEFAULT_BASE_URLS = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com"}
# No model is assumed for OpenAI compatible endpoints: relays differ too much.
DEFAULT_MODELS = {"anthropic": "claude-opus-5-5"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


@dataclass(frozen=True)
class LLMConfig:
    provider: str
    api_key: str = field(repr=False)
    base_url: str
    model: str


def config_path() -> Path:
    override = os.environ.get("ENVUP_CONFIG")
    return Path(override) if override else Path.home() / ".config" / "envup" / "config.toml"


def _file_settings() -> dict[str, str]:
    path = config_path()
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise EnvUpError("llm_config_unreadable", path=str(path)) from error
    table = data.get("llm") if isinstance(data.get("llm"), dict) else data
    return {str(k): str(v) for k, v in table.items() if isinstance(v, str)}


def load_config() -> LLMConfig | None:
    """``None`` when no API key is configured: envup then works without an LLM."""
    stored = _file_settings()

    def setting(name: str) -> str:
        return (os.environ.get(f"ENVUP_{name.upper()}") or stored.get(name, "")).strip()

    api_key = setting("api_key")
    if not api_key:
        return None
    base_url = setting("base_url").rstrip("/")
    model = setting("model")
    provider = setting("provider").lower()
    if not provider:
        host = urlparse(base_url).hostname or ""
        claude_by_default = not base_url and model.startswith("claude")
        provider = "anthropic" if "anthropic" in host or claude_by_default else "openai"
    if provider not in PROVIDERS:
        raise EnvUpError("llm_bad_provider", provider=provider)
    base_url = base_url or DEFAULT_BASE_URLS[provider]
    parsed = urlparse(base_url)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in LOCAL_HOSTS
    ):
        # The key would travel unencrypted.
        raise EnvUpError("llm_insecure_url", url=base_url)
    model = model or DEFAULT_MODELS.get(provider, "")
    if not model:
        raise EnvUpError("llm_model_missing")
    return LLMConfig(provider, api_key, base_url, model)
