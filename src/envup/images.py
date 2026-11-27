"""Knowledge about the official base images envup is allowed to use."""

from __future__ import annotations

import re

OFFICIAL_IMAGES = ("node", "python", "eclipse-temurin", "golang", "mysql", "postgres", "redis", "mongo")

# Tags that are published for amd64 only.
_AMD64_ONLY = (re.compile(r"^mysql:5(\.|$|-)"), re.compile(r"^mongo:[34](\.|$|-)"))


def amd64_only(image: str) -> bool:
    return any(pattern.match(image) for pattern in _AMD64_ONLY)


def image_name(image: str) -> str:
    """``docker.io/library/node:22`` -> ``node``."""
    name = image.split("@", 1)[0]
    for prefix in ("docker.io/library/", "docker.io/", "library/"):
        name = name.removeprefix(prefix)
    return name.rsplit(":", 1)[0] if ":" in name.rsplit("/", 1)[-1] else name


def image_problem(image: str) -> str | None:
    """Why an image reference breaks the rules, or ``None`` if it is acceptable."""
    if image_name(image) not in OFFICIAL_IMAGES:
        return "unofficial"
    last = image.rsplit("/", 1)[-1]
    if "@sha256:" in image:
        return None
    if ":" not in last:
        return "untagged"
    tag = last.split(":", 1)[1]
    if tag == "latest" or not re.search(r"\d", tag):
        return "untagged"
    return None
