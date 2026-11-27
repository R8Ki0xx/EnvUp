"""Rules about files and values that must never leak."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

_ENV_EXAMPLE_MARKERS = ("example", "sample", "template", "dist")

_SECRET_GLOBS = (
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "credentials*",
    ".envrc",
    ".netrc",
)

# Well known secret formats, used both to redact text and to refuse output.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----)?"
        ),
    ),
    ("api_key", re.compile(r"(?<![A-Za-z0-9_\-])sk-[A-Za-z0-9_\-]{16,}")),
    ("github_token", re.compile(r"(?<![A-Za-z0-9])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}")),
    ("github_token", re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}")),
    ("aws_access_key", re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])")),
    (
        "jwt",
        re.compile(r"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{4,}\.[A-Za-z0-9_\-]{4,}"),
    ),
)
# ``scheme://user:password@host``; group "password" is the sensitive part.
URL_PASSWORD = re.compile(
    r"(?P<prefix>[A-Za-z][A-Za-z0-9+.\-]*://[^/\s:@'\"]*:)"
    r"(?P<password>\$\{[^}\s]*\}|[^\s'\"/]+)(?=@)"
)
_PLACEHOLDERS = {
    "password",
    "passwd",
    "pass",
    "pwd",
    "secret",
    "changeme",
    "change_me",
    "change-me",
    "your_password",
    "yourpassword",
    "your-password",
    "example",
    "token",
}
SECRET_NAME = re.compile(
    r"(PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIAL)", re.IGNORECASE
)


@dataclass(frozen=True)
class SecretFinding:
    path: str
    line: int
    rule: str


def is_env_example(name: str) -> bool:
    lower = name.lower()
    # Whole dot separated words only: ".env.distributed" is not an example file.
    return ".env" in lower and bool(set(lower.split(".")).intersection(_ENV_EXAMPLE_MARKERS))


def is_secret_file(name: str) -> bool:
    """True when the content of a file with this name must never be read."""
    lower = name.lower()
    if lower == ".env" or lower.startswith(".env.") or lower.endswith(".env"):
        return not is_env_example(lower)
    return any(fnmatch.fnmatch(lower, pattern) for pattern in _SECRET_GLOBS)


def is_secret_path(path: Path) -> bool:
    """Check the name itself and, for symlinks, the name of the target."""
    if is_secret_file(path.name):
        return True
    try:
        return is_secret_file(path.resolve().name)
    except OSError:
        return True


def excludes_env_files(dockerignore: str) -> bool:
    """Does this .dockerignore keep ``.env`` files out of the build context?"""
    lines = {line.strip() for line in dockerignore.splitlines()}
    return bool(lines.intersection({"**/.env", "**/.env*", "**/*.env"}))


def is_placeholder(value: str) -> bool:
    """Obviously not a real secret: empty, a variable reference or a dummy word."""
    text = value.strip().strip("'\"")
    if not text or text.startswith(("$", "<", "{{", "your", "YOUR")):
        return True
    if text.lower() in _PLACEHOLDERS:
        return True
    return bool(re.fullmatch(r"[xX*.\-_]+", text))


def find_secrets(text: str) -> Iterator[tuple[int, str]]:
    """``(line, rule)`` of everything that looks like a real secret."""
    for rule, pattern in SECRET_PATTERNS:
        for match in pattern.finditer(text):
            yield text.count("\n", 0, match.start()) + 1, rule
    for match in URL_PASSWORD.finditer(text):
        if not is_placeholder(match.group("password")):
            yield text.count("\n", 0, match.start()) + 1, "url_password"


def _logical_lines(text: str) -> Iterator[tuple[int, str]]:
    """Dockerfile instructions with line continuations joined."""
    buffer, start = "", 0
    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("#"):
            continue
        if not buffer:
            start = number
        if line.rstrip().endswith("\\"):
            buffer += line.rstrip()[:-1] + " "
            continue
        yield start, buffer + line
        buffer = ""
    if buffer:
        yield start, buffer


def check_dockerfile(text: str) -> Iterator[tuple[int, str]]:
    """No secret files copied into the image, no secrets baked into ENV or ARG."""
    for number, line in _logical_lines(text):
        words = line.split()
        if not words:
            continue
        instruction = words[0].upper()
        if instruction in ("COPY", "ADD"):
            arguments = [w for w in words[1:] if not w.startswith("--")]
            joined = " ".join(arguments)
            if joined.startswith("["):
                arguments = re.findall(r'"([^"]*)"', joined)
            for source in arguments[:-1]:
                name = source.rstrip("/").rsplit("/", 1)[-1]
                if is_secret_file(name) or fnmatch.fnmatch(name, ".env*") and not is_env_example(name):
                    yield number, "copies_secret_file"
        elif instruction in ("ENV", "ARG"):
            rest = line.split(None, 1)[1] if len(words) > 1 else ""
            pairs = re.findall(r"([A-Za-z_]\w*)=(\"[^\"]*\"|'[^']*'|\S*)", rest)
            if not pairs and len(words) > 2 and "=" not in words[1]:
                pairs = [(words[1], rest.split(None, 1)[1])]
            for key, value in pairs:
                if SECRET_NAME.search(key) and not is_placeholder(value):
                    yield number, "secret_in_env"


def check_environment(text: str) -> Iterator[tuple[int, str]]:
    """YAML mappings such as compose ``environment`` must not hold literal secrets."""
    for number, line in enumerate(text.splitlines(), start=1):
        match = re.match(r"^\s*-?\s*([A-Za-z_]\w*)\s*[:=]\s*(.+?)\s*$", line)
        if not match or not SECRET_NAME.search(match.group(1)):
            continue
        if match.group(1) != match.group(1).upper():
            continue
        value = re.sub(r"\s+#.*$", "", match.group(2))
        if not is_placeholder(value):
            yield number, "secret_in_environment"


def check_env_example(text: str) -> Iterator[tuple[int, str]]:
    """An example file may hold dummy values, not long random looking secrets."""
    dummy = re.compile(r"your|example|change|dummy|replace|placeholder|xxxx", re.IGNORECASE)
    for number, line in enumerate(text.splitlines(), start=1):
        match = re.match(r"^\s*(?:export\s+)?([A-Za-z_]\w*)\s*=\s*(.*?)\s*$", line)
        if not match or not SECRET_NAME.search(match.group(1)):
            continue
        value = re.sub(r"\s+#.*$", "", match.group(2)).strip("'\"")
        if is_placeholder(value) or "://" in value or dummy.search(value):
            continue
        if len(value) >= 16 and re.search(r"[A-Za-z]", value) and re.search(r"\d", value):
            yield number, "secret_in_env_example"


def check_artifacts(files: dict[str, str]) -> list[SecretFinding]:
    """Scan files envup is about to write; any finding means they must not be written."""
    findings: list[SecretFinding] = []
    for path, content in files.items():
        name = path.rsplit("/", 1)[-1]
        hits = list(find_secrets(content))
        if name.startswith("Dockerfile"):
            hits += check_dockerfile(content)
        if name.endswith((".yaml", ".yml")):
            hits += check_environment(content)
        if is_env_example(name):
            hits += check_env_example(content)
        findings += [SecretFinding(path, line, rule) for line, rule in dict.fromkeys(hits)]
    return findings
