"""Rule based explanation of the most common failures."""

from __future__ import annotations

import re

# (catalogue key suffix, pattern). Order matters: the first match wins.
RULES: tuple[tuple[str, str], ...] = (
    ("disk_full", r"no space left on device|ENOSPC"),
    ("port_busy", r"port is already allocated|address already in use|ports are not available"),
    (
        "registry",
        r"toomanyrequests|failed to resolve source metadata|failed to authorize|"
        r"TLS handshake timeout|registry-1\.docker\.io.*(timeout|EOF|refused)",
    ),
    ("bad_tag", r"manifest unknown|not found: manifest|docker\.io/library/[\w\-]+:[\w.\-]+: not found"),
    ("platform", r"no matching manifest for|exec format error"),
    (
        "system_library",
        r"mysql_config.*not found|pg_config executable not found|Can not find valid pkg-config|"
        r"fatal error: [\w/.\-]+\.h: No such file|gcc.*(not found|No such file)|"
        r"lib[\w+.\-]+\.so[\d.]*: cannot open shared object file|error: command '.*gcc' failed",
    ),
    (
        "runtime_version",
        r"EBADENGINE|Unsupported engine|requires Node(\.js)?|requires a different Python|"
        r"release version \d+ not supported|invalid (source|target) release|"
        r"UnsupportedClassVersionError|Requires-Python",
    ),
    (
        "network",
        r"ETIMEDOUT|ECONNRESET|EAI_AGAIN|Temporary failure (in name resolution|resolving)|"
        r"Could not transfer artifact|Read timed out|Network is unreachable|"
        r"could not resolve plugin artifact|Could not (GET|HEAD) |terminated the handshake|"
        r"SSLException|SSL_ERROR|unexpected eof while reading",
    ),
    (
        "database",
        r"ECONNREFUSED|Communications link failure|Connection refused|Can't connect to MySQL|"
        r"could not connect to server|MongoServerSelectionError",
    ),
    (
        "dependency_missing",
        r"ModuleNotFoundError|Cannot find module|No module named|ClassNotFoundException|"
        r"command not found|executable file not found",
    ),
    (
        "source",
        r"SyntaxError|IndentationError|COMPILATION ERROR|Compilation failed|Type error:|"
        r"error TS\d+",
    ),
)


def diagnose(log: str, stage: str, reason: str) -> str:
    """Catalogue key suffix (``verify.cause.<key>``) of the most likely cause."""
    for key, pattern in RULES:
        if re.search(pattern, log, re.IGNORECASE):
            return key
    if reason == "timeout":
        return "timeout"
    if stage == "health":
        return "no_response" if reason == "no_response" else "crashed"
    return "unknown"
