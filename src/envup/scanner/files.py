"""Read-only access to a project tree.

Every file the scanner or the generator looks at goes through :class:`ProjectFiles`,
which is the single place that refuses to open secret files.
"""

from __future__ import annotations

import codecs
import os
import re
from pathlib import Path, PurePosixPath

from envup.security import is_secret_file, is_secret_path

# Never descended into.
ALWAYS_IGNORED = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".next",
    ".nuxt",
    ".gradle",
    ".idea",
    ".envup",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    "site-packages",
}
# Build output folders: only ignored next to a manifest, so that a source
# package that happens to be called ``build`` is still scanned.
OUTPUT_DIRS = {"target", "build", "dist", "out", "coverage", "vendor"}
MANIFESTS = {
    "package.json",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "pyproject.toml",
    "requirements.txt",
    "Pipfile",
    "setup.py",
    "go.mod",
    "composer.json",
}

MAX_FILES = 20_000
MAX_FILE_BYTES = 1_000_000


def join(directory: str, name: str) -> str:
    return name if directory in (".", "") else f"{directory}/{name}"


def is_within(path: str, directory: str) -> bool:
    return directory in (".", "") or path == directory or path.startswith(directory + "/")


class ProjectFiles:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.files: list[str] = []
        self.dirs: list[str] = ["."]
        self.secret_files: list[str] = []
        self.truncated = False
        self._cache: dict[str, str | None] = {}
        self._walk()
        self._file_set = set(self.files)

    def _walk(self) -> None:
        for current, dirnames, filenames in os.walk(self.root):
            current_path = Path(current)
            relative = current_path.relative_to(self.root).as_posix()
            has_manifest = bool(MANIFESTS.intersection(filenames))
            kept = []
            for name in sorted(dirnames):
                if name in ALWAYS_IGNORED:
                    continue
                if has_manifest and name in OUTPUT_DIRS:
                    continue
                child = current_path / name
                if child.is_symlink() or (child / "pyvenv.cfg").is_file():
                    continue
                kept.append(name)
                self.dirs.append(join(relative, name))
            dirnames[:] = kept
            for name in sorted(filenames):
                if is_secret_file(name):
                    self.secret_files.append(join(relative, name))
                    continue
                if len(self.files) >= MAX_FILES:
                    self.truncated = True
                    return
                self.files.append(join(relative, name))

    def exists(self, relative: str) -> bool:
        return relative in self._file_set

    def under(self, directory: str, exclude: tuple[str, ...] = ()) -> list[str]:
        return [
            path
            for path in self.files
            if is_within(path, directory) and not any(is_within(path, other) for other in exclude)
        ]

    def _safe_path(self, relative: str) -> Path | None:
        # Only files the walk listed can be opened: that excludes secret files,
        # ignored folders and anything reached through ``..``.
        if relative not in self._file_set:
            return None
        path = self.root / PurePosixPath(relative)
        try:
            # A symlink may point at a secret or outside the project.
            if path.is_symlink() and (
                is_secret_path(path) or not path.resolve().is_relative_to(self.root)
            ):
                return None
            if path.stat().st_size > MAX_FILE_BYTES or not path.is_file():
                return None
        except OSError:
            return None
        return path

    def read_bytes(self, relative: str) -> bytes | None:
        path = self._safe_path(relative)
        if path is None:
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None

    def read(self, relative: str) -> str | None:
        """Return the text of a file, or ``None`` if it is missing, huge or secret."""
        if relative not in self._cache:
            data = self.read_bytes(relative)
            if data is None:
                self._cache[relative] = None
            elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
                # ``pip freeze > requirements.txt`` in Windows PowerShell writes UTF-16.
                self._cache[relative] = data.decode("utf-16", errors="replace")
            else:
                self._cache[relative] = data.decode("utf-8-sig", errors="replace")
        return self._cache[relative]

    def line_of(self, relative: str, pattern: str) -> int:
        """1-based line number of the first match, or 0."""
        text = self.read(relative)
        if text is None:
            return 0
        match = re.search(pattern, text, re.MULTILINE)
        return text.count("\n", 0, match.start()) + 1 if match else 0

    def evidence(self, relative: str, pattern: str | None = None, line: int = 0) -> str:
        if pattern and not line:
            line = self.line_of(relative, pattern)
        return f"{relative}:{line}" if line else relative
