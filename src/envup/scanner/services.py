"""Detect backing services (databases, caches) from packages and config files."""

from __future__ import annotations

import re

from envup.models import DEFAULT_DEPENDENCY_VERSIONS, DependencyProfile, ServiceProfile
from envup.scanner.base import DirContext, Detector
from envup.security import is_env_example

CONFIG_PATTERNS: dict[str, tuple[str, ...]] = {
    "mysql": (
        r"jdbc:(?:mysql|mariadb):",
        r"\bmysql(?:\+\w+)?://",
        r"django\.db\.backends\.mysql",
        r"provider\s*=\s*\"mysql\"",
        r"^\s*DB_CONNECTION\s*=\s*mysql",
        r"^\s*MYSQL_(?:HOST|URL|DATABASE)\s*=",
    ),
    "postgresql": (
        r"jdbc:postgresql:",
        r"\bpostgres(?:ql)?(?:\+\w+)?://",
        r"django\.db\.backends\.postgresql",
        r"provider\s*=\s*\"postgres(?:ql)?\"",
        r"^\s*(?:POSTGRES_(?:HOST|URL|DB)|PGHOST)\s*=",
    ),
    "redis": (
        r"\brediss?://",
        r"^\s*REDIS_(?:HOST|URL|PORT)\s*=",
        r"^\s*spring\.(?:data\.)?redis\.",
        r"^\s+redis:\s*$",
        r"django_redis\.",
    ),
    "mongodb": (
        r"\bmongodb(?:\+srv)?://",
        r"^\s*MONGO(?:DB)?_(?:HOST|URL|URI)\s*=",
        r"^\s*spring\.(?:data\.)?mongodb\.",
        r"^\s+mongodb:\s*$",
        r"provider\s*=\s*\"mongodb\"",
    ),
}

_CONFIG_FILE = re.compile(
    r"(^|/)("
    r"(application|bootstrap)[\w\-]*\.(ya?ml|properties)"
    r"|settings\.py|settings/\w+\.py|database\.(py|js|ts|yml)"
    r"|schema\.prisma"
    r")$"
)


def _is_config(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return bool(_CONFIG_FILE.search(path)) or is_env_example(name)


def detect_dependencies(
    services: list[tuple[ServiceProfile, DirContext, Detector]], root: DirContext
) -> list[DependencyProfile]:
    package_hits: dict[str, dict[str, str]] = {}
    config_hits: dict[str, dict[str, str]] = {}

    for profile, ctx, detector in services:
        for name, evidence in detector.dependency_sources(ctx):
            kind = detector.service_packages.get(name)
            if kind:
                package_hits.setdefault(kind, {}).setdefault(profile.name, evidence)
        configs = [p for p in ctx.all_files() if _is_config(p)]
        for kind, patterns in CONFIG_PATTERNS.items():
            for pattern in patterns:
                hit = next(ctx.search(configs, pattern), None)
                if hit:
                    config_hits.setdefault(kind, {}).setdefault(profile.name, f"{hit[0]}:{hit[1]}")
                    break

    # A shared .env.example in the root of a monorepo belongs to no single service.
    shared: dict[str, str] = {}
    if all(ctx.directory != "." for _, ctx, _ in services):
        examples = [p for p in root.files.files if "/" not in p and is_env_example(p)]
        for kind, patterns in CONFIG_PATTERNS.items():
            for pattern in patterns:
                hit = next(root.search(examples, pattern), None)
                if hit:
                    shared[kind] = f"{hit[0]}:{hit[1]}"
                    break

    result = []
    for kind in CONFIG_PATTERNS:
        packages = package_hits.get(kind, {})
        configs = config_hits.get(kind, {})
        if kind in shared and not configs:
            configs = {name: shared[kind] for name in (packages or {s[0].name: None for s in services})}
        if not packages and not configs:
            continue
        confidence = 0.95 if packages and configs else 0.8 if configs else 0.7
        evidence = next(iter((configs or packages).values()))
        result.append(
            DependencyProfile(
                type=kind,
                version=DEFAULT_DEPENDENCY_VERSIONS[kind],
                confidence=confidence,
                evidence=evidence,
                used_by=sorted({*packages, *configs}),
            )
        )
    return result
