"""Remove secrets from text before it is stored in run logs or sent to an LLM."""

from __future__ import annotations

import re

from envup.security import SECRET_NAME, SECRET_PATTERNS, URL_PASSWORD, is_placeholder

MASK = "[REDACTED]"

# KEY=value / "key": "value" / password: value, where the key sounds secret.
_ASSIGNMENT = re.compile(
    r"(?P<key>[A-Za-z0-9_.\-]*(?:password|passwd|pwd|secret|token|api[_\-]?key|access[_\-]?key|"
    r"private[_\-]?key|credential)[A-Za-z0-9_.\-]*[\"']?\s*(?:=>|=|:)\s*)"
    r"(?P<value>\"[^\"\r\n]*\"|'[^'\r\n]*'|\$\{[^}\r\n]*\}|[^\s,;&\"'}\]]+)",
    re.IGNORECASE,
)
# ``https://<token>@host``: a long user part without a password is usually a token.
_URL_TOKEN = re.compile(r"(?P<prefix>\bhttps?://)[A-Za-z0-9_\-]{16,}(?=@)")
_AUTH_HEADER = re.compile(r"(?P<key>\b(?:Bearer|Basic)\s+)(?P<value>[A-Za-z0-9+/._\-=]{8,})")


def _mask_assignment(match: re.Match[str]) -> str:
    value = match.group("value")
    # ``${NAME:-default}`` is a reference with a default, not an assignment.
    if match.string[: match.start()].endswith("${"):
        return match.group(0)
    if is_placeholder(value) or value.strip("\"'") in ("true", "false", "null", "None"):
        return match.group(0)
    quote = value[0] if value[0] in "\"'" else ""
    return f"{match.group('key')}{quote}{MASK}{quote}"


# Compose error messages about an env file may quote the offending line.
_ENV_ERROR_WORDS = r"(?:line \d+|unexpected|failed to read|cannot contain|unterminated)"
_ENV_FILE_ERROR = re.compile(
    rf"^.*(?:\.env\b.*{_ENV_ERROR_WORDS}|{_ENV_ERROR_WORDS}.*\.env\b(?!\.)).*$",
    re.IGNORECASE | re.MULTILINE,
)
ENV_WITHHELD = "[envup] could not read an .env file; the message is withheld because it may quote it"


def redact(text: str) -> str:
    text = _ENV_FILE_ERROR.sub(ENV_WITHHELD, text)
    for _, pattern in SECRET_PATTERNS:
        text = pattern.sub(MASK, text)

    def mask_url(match: re.Match[str]) -> str:
        password = match.group("password")
        # References such as ${VAR} are not secrets; everything else is hidden.
        if password.startswith("$"):
            return match.group(0)
        return match.group("prefix") + MASK

    text = URL_PASSWORD.sub(mask_url, text)
    text = _URL_TOKEN.sub(lambda m: m.group("prefix") + MASK, text)
    text = _AUTH_HEADER.sub(lambda m: m.group("key") + MASK, text)
    return _ASSIGNMENT.sub(_mask_assignment, text)


__all__ = ["MASK", "SECRET_NAME", "redact"]
