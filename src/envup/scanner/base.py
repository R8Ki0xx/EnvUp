"""The detector plugin interface.

Adding a technology stack means adding one module to this package that defines a
:class:`Detector` subclass (plus its Dockerfile template). The core discovers it.
"""

from __future__ import annotations

import importlib
import pkgutil
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, ClassVar

from envup.models import Finding, ServiceProfile, ServiceSpec
from envup.scanner.files import ProjectFiles, join
from envup.security import is_env_example

# Variables provided by the operating system or the tooling, not by the user.
SYSTEM_ENV_VARS = {
    "PATH",
    "HOME",
    "PWD",
    "USER",
    "SHELL",
    "TERM",
    "TZ",
    "LANG",
    "CI",
    "NODE_ENV",
    "HOSTNAME",
    "TEMP",
    "TMP",
    "TMPDIR",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "JAVA_HOME",
    "PYTHONPATH",
}
TEST_DIRS = {"test", "tests", "__tests__", "e2e", "spec"}


@dataclass
class DirContext:
    """One candidate service directory."""

    files: ProjectFiles
    directory: str = "."
    exclude: tuple[str, ...] = ()

    def path(self, name: str) -> str:
        return join(self.directory, name)

    def has(self, name: str) -> bool:
        return self.files.exists(self.path(name))

    def read(self, name: str) -> str | None:
        return self.files.read(self.path(name))

    def find_up(self, name: str) -> str | None:
        """Look for ``name`` here, then in every parent up to the project root."""
        parts = [] if self.directory == "." else self.directory.split("/")
        while True:
            candidate = "/".join([*parts, name])
            if self.files.exists(candidate):
                return candidate
            if not parts:
                return None
            parts.pop()

    def all_files(self) -> list[str]:
        return self.files.under(self.directory, self.exclude)

    def sources(self, *suffixes: str, include_tests: bool = False) -> list[str]:
        found = []
        for path in self.all_files():
            if not path.endswith(suffixes):
                continue
            if not include_tests and TEST_DIRS.intersection(path.split("/")[:-1]):
                continue
            found.append(path)
        return found

    def search(
        self, paths: Iterable[str], pattern: str, flags: int = 0
    ) -> Iterator[tuple[str, int, re.Match[str]]]:
        """Yield ``(path, line, match)`` for every non-comment line that matches."""
        regex = re.compile(pattern, flags)
        # Cheap whole file test first: most files match none of the patterns.
        prefilter = re.compile(pattern, flags | re.MULTILINE)
        for path in paths:
            text = self.files.read(path)
            if text is None or not prefilter.search(text):
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if line.lstrip().startswith(("#", "//", "*")):
                    continue
                for match in regex.finditer(line):
                    yield path, number, match

    def env_example_files(self) -> list[str]:
        local = [
            p
            for p in self.all_files()
            if is_env_example(p.rsplit("/", 1)[-1])
        ]
        return local

    def collect_env_vars(
        self, sources: list[str], patterns: Iterable[str]
    ) -> tuple[list[str], Finding]:
        """Collect environment variable *names* from code and example files."""
        names: dict[str, str] = {}
        for path, line, match in self.search(
            self.env_example_files(), r"^\s*(?:export\s+)?([A-Za-z_]\w*)\s*="
        ):
            names.setdefault(match.group(1), f"{path}:{line}")
        for pattern in patterns:
            for path, line, match in self.search(sources, pattern):
                names.setdefault(match.group(1), f"{path}:{line}")
        for system in SYSTEM_ENV_VARS:
            names.pop(system, None)
        evidence = next(iter(names.values()), "")
        return sorted(names), Finding(confidence=0.9 if names else 0.8, evidence=evidence)

    def first_port(
        self, paths: list[str], patterns: Iterable[str]
    ) -> tuple[int, str] | None:
        for pattern in patterns:
            for path, line, match in self.search(paths, pattern):
                port = int(match.group(1))
                if 0 < port < 65536:
                    return port, f"{path}:{line}"
        return None


class Detector(ABC):
    language: ClassVar[str]
    # Folder under generator/templates; "<framework>.Dockerfile.j2" wins over base.
    template: ClassVar[str]
    # Dependency package name -> dependency service type.
    service_packages: ClassVar[dict[str, str]] = {}

    @abstractmethod
    def matches(self, ctx: DirContext) -> bool:
        """Does this directory contain a project of this stack?"""

    def loose_matches(self, ctx: DirContext) -> bool:
        """Weaker test, only used when no directory matched at all."""
        return False

    @abstractmethod
    def detect(self, ctx: DirContext) -> ServiceProfile:
        """Describe the service in this directory."""

    def owned_subdirs(self, ctx: DirContext) -> list[str]:
        """Sub directories that are modules of this project, not separate services."""
        return []

    def dependency_sources(self, ctx: DirContext) -> list[tuple[str, str]]:
        """``(package name, evidence)`` for every declared dependency."""
        return []

    # --- generation hooks -------------------------------------------------

    def facts(self, ctx: DirContext, spec: ServiceSpec) -> dict[str, Any]:
        """Template variables that depend on what is on disk."""
        return {}

    def devcontainer_extensions(self, spec: ServiceSpec) -> list[str]:
        return []

    def post_create_command(self, spec: ServiceSpec, facts: dict[str, Any]) -> str | None:
        return None


@lru_cache(maxsize=1)
def _detector_classes() -> tuple[type[Detector], ...]:
    package = importlib.import_module("envup.scanner")
    for module in pkgutil.iter_modules(package.__path__):
        importlib.import_module(f"envup.scanner.{module.name}")
    return tuple(sorted(Detector.__subclasses__(), key=lambda cls: cls.__name__))


def get_detectors() -> list[Detector]:
    return [cls() for cls in _detector_classes()]


def detector_for(language: str) -> Detector | None:
    return next((d for d in get_detectors() if d.language == language), None)
