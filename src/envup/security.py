"""Rules about files and values that must never leak."""

from __future__ import annotations

import fnmatch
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


def is_env_example(name: str) -> bool:
    lower = name.lower()
    return ".env" in lower and any(marker in lower for marker in _ENV_EXAMPLE_MARKERS)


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
