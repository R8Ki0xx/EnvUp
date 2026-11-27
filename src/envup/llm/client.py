"""Ask for JSON, validate it with Pydantic, retry once, count tokens."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from envup.errors import EnvUpError
from envup.llm.provider import LLMProvider
from envup.llm.redact import redact

Model = TypeVar("Model", bound=BaseModel)


def estimate_tokens(text: str) -> int:
    """Rough estimate: four ASCII characters or one other character per token."""
    ascii_count = sum(1 for char in text if ord(char) < 128)
    return ascii_count // 4 + (len(text) - ascii_count) + 1


def extract_json(text: str) -> object:
    """Accept bare JSON, fenced JSON, or JSON surrounded by prose."""
    stripped = text.strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        start = stripped.find("{")
        if start < 0:
            raise
        value, _ = json.JSONDecoder().raw_decode(stripped[start:])
        return value


class LLMClient:
    def __init__(self, provider: LLMProvider):
        self.provider = provider
        self.requests = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.estimated = False

    @property
    def model(self) -> str:
        return self.provider.config.model

    def usage(self) -> dict:
        return {
            "requests": self.requests,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "estimated": self.estimated,
        }

    def ask(
        self,
        system: str,
        user: str,
        model: type[Model],
        *,
        log_dir: Path | None = None,
        name: str = "llm",
    ) -> Model:
        """Everything sent is redacted here, so no caller can forget to."""
        schema = json.dumps(model.model_json_schema(), ensure_ascii=False)
        system = f"{system}\n\nReply with one JSON object only, matching this schema:\n{schema}"
        user = redact(user)
        problem = ""
        for attempt in (1, 2):
            prompt = user
            if problem:
                prompt += (
                    "\n\nYour previous reply could not be used: "
                    f"{problem}\nReply again with valid JSON only."
                )
            if log_dir:
                self._log(log_dir / f"{name}-request-{attempt}.json", {"system": system, "user": prompt})
            completion = self.provider.complete(system, prompt)
            self.requests += 1
            if completion.input_tokens or completion.output_tokens:
                self.input_tokens += completion.input_tokens
                self.output_tokens += completion.output_tokens
            else:
                self.estimated = True
                self.input_tokens += estimate_tokens(system + prompt)
                self.output_tokens += estimate_tokens(completion.text)
            if log_dir:
                self._log(log_dir / f"{name}-response-{attempt}.json", {"text": completion.text})
            try:
                return model.model_validate(extract_json(completion.text))
            except (json.JSONDecodeError, ValidationError) as error:
                problem = " ".join(str(error).split())[:500]
        raise EnvUpError("llm_invalid_json", detail=redact(problem)[:300])

    @staticmethod
    def _log(path: Path, payload: dict[str, str]) -> None:
        text = json.dumps({k: redact(v) for k, v in payload.items()}, indent=2, ensure_ascii=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8", newline="\n")
