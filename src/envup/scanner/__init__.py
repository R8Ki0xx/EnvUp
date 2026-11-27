"""Static project scan. Files are read, project code is never executed."""

from __future__ import annotations

import re
from pathlib import Path

from envup.errors import EnvUpError
from envup.i18n import t
from envup.models import ProjectProfile, ServiceProfile
from envup.scanner.base import DirContext, Detector, detector_for, get_detectors
from envup.scanner.files import ProjectFiles, is_within
from envup.scanner.services import detect_dependencies

__all__ = ["ProjectFiles", "DirContext", "detector_for", "sanitize_name", "scan"]

MAX_DEPTH = 3
# Folders whose contents are not services of the project itself.
NON_SERVICE_DIRS = {
    "test",
    "tests",
    "__tests__",
    "e2e",
    "example",
    "examples",
    "sample",
    "samples",
    "fixtures",
    "docs",
    "templates",
    "static",
    "public",
    "scripts",
}


def sanitize_name(raw: str, fallback: str = "app") -> str:
    """A name that is valid for a compose service and project."""
    name = re.sub(r"[^a-z0-9_\-]+", "-", raw.lower()).strip("-_")
    return name or fallback


def _candidates(files: ProjectFiles, detectors: list[Detector]) -> list[tuple[str, list[Detector]]]:
    found: list[tuple[str, list[Detector]]] = []
    owned: list[str] = []
    for directory in sorted(files.dirs, key=lambda d: (0 if d == "." else d.count("/") + 1, d)):
        parts = [] if directory == "." else directory.split("/")
        if len(parts) > MAX_DEPTH or NON_SERVICE_DIRS.intersection(parts):
            continue
        if any(is_within(directory, other) for other in owned):
            continue
        ctx = DirContext(files, directory)
        matching = [d for d in detectors if d.matches(ctx)]
        if not matching:
            continue
        found.append((directory, matching))
        for detector in matching:
            owned += detector.owned_subdirs(ctx)
    if not found:
        ctx = DirContext(files, ".")
        loose = [d for d in detectors if d.loose_matches(ctx)]
        if loose:
            found.append((".", loose))
    return found


def _score(profile: ServiceProfile) -> tuple[int, int, float]:
    web = profile.framework not in ("generic", "script")
    start = profile.findings.get("start_command")
    return (int(web), int(profile.start_command is not None), start.confidence if start else 0.0)


def _is_weak(profile: ServiceProfile) -> bool:
    """A library or tooling folder rather than something that can be started."""
    if profile.framework not in ("generic", "script"):
        return False
    finding = profile.findings.get("start_command")
    return profile.start_command is None or (finding is not None and finding.confidence < 0.5)


def scan(root: Path) -> ProjectProfile:
    root = Path(root)
    if not root.is_dir():
        raise EnvUpError("path_not_found", path=str(root))
    files = ProjectFiles(root)
    detectors = get_detectors()
    warnings: list[str] = []

    candidates = _candidates(files, detectors)
    directories = [directory for directory, _ in candidates]
    detected: list[tuple[ServiceProfile, DirContext, Detector]] = []
    for directory, matching in candidates:
        nested = tuple(
            other for other in directories if other != directory and is_within(other, directory)
        )
        ctx = DirContext(files, directory, nested)
        results = [(detector.detect(ctx), ctx, detector) for detector in matching]
        results.sort(key=lambda item: _score(item[0]), reverse=True)
        if len(results) > 1:
            warnings.append(
                t(
                    "scan.warn.multiple_stacks",
                    path=directory,
                    chosen=results[0][0].language,
                    others=", ".join(item[0].language for item in results[1:]),
                )
            )
        detected.append(results[0])

    if len(detected) > 1:
        strong = [item for item in detected if not _is_weak(item[0])]
        if strong:
            detected = strong
    kept = {item[1].directory for item in detected}
    # Files of dropped sub folders belong to their parent again.
    for _, ctx, _ in detected:
        ctx.exclude = tuple(other for other in ctx.exclude if other in kept)

    used: set[str] = set()
    root_name = sanitize_name(files.root.name)
    for profile, ctx, _ in detected:
        base = root_name if ctx.directory == "." else sanitize_name(ctx.directory.rsplit("/", 1)[-1])
        if base in ("mysql", "postgresql", "redis", "mongodb", "postgres", "mongo"):
            base = f"{base}-app"
        name, number = base, 2
        while name in used:
            name, number = f"{base}-{number}", number + 1
        used.add(name)
        profile.name = name

    root_ctx = DirContext(files, ".")
    dependencies = detect_dependencies(detected, root_ctx)

    for secret in files.secret_files:
        if secret.rsplit("/", 1)[-1].lower().startswith(".env"):
            warnings.append(t("scan.warn.env_ignored", path=secret))
    for path in files.files:
        name = path.rsplit("/", 1)[-1]
        if name.endswith(".sh") or name in ("mvnw", "gradlew"):
            data = files.read_bytes(path)
            if data and b"\r\n" in data:
                warnings.append(t("scan.warn.crlf", path=path))
    package_json = files.read("package.json") or ""
    if files.exists("pnpm-workspace.yaml") or re.search(r'"workspaces"\s*:', package_json):
        warnings.append(t("scan.warn.workspaces"))
    if files.truncated:
        warnings.append(t("scan.warn.truncated", count=len(files.files)))
    if not detected:
        warnings.append(t("scan.warn.no_services"))

    return ProjectProfile(
        services=[item[0] for item in detected],
        dependencies=dependencies,
        warnings=warnings,
    )
