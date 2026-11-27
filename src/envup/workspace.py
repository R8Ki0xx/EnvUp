"""The ``.envup/`` folder (backups, run logs) and the project's .gitignore."""

from __future__ import annotations

import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

WORKSPACE = ".envup"


def timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]


def _gitignore_lines(root: Path) -> list[str]:
    path = root / ".gitignore"
    if not path.is_file():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8", errors="replace").splitlines()]


def add_ignore_entry(root: Path, entry: str) -> None:
    path = root / ".gitignore"
    existing = path.read_bytes() if path.is_file() else b""
    newline = b"\r\n" if b"\r\n" in existing else b"\n"
    if existing and not existing.endswith(b"\n"):
        existing += newline
    path.write_bytes(existing + entry.encode("utf-8") + newline)


def ensure_workspace(root: Path) -> Path:
    """Create ``.envup/`` and make sure Git ignores it."""
    folder = root / WORKSPACE
    folder.mkdir(exist_ok=True)
    wanted = {WORKSPACE, f"{WORKSPACE}/", f"/{WORKSPACE}", f"/{WORKSPACE}/"}
    if not wanted.intersection(_gitignore_lines(root)):
        add_ignore_entry(root, f"{WORKSPACE}/")
    return folder


def env_is_ignored(root: Path) -> bool:
    """Would Git ignore a ``.env`` file in the project root?"""
    git = shutil.which("git")
    if git:
        done = subprocess.run(
            [git, "check-ignore", "--quiet", "--no-index", ".env"],
            cwd=root,
            capture_output=True,
            check=False,
        )
        if done.returncode in (0, 1):
            return done.returncode == 0
    pattern = re.compile(r"^(\*\*/|/)?(\.env|\.env\*|\*\.env|\.env\.\*)$")
    lines = _gitignore_lines(root)
    return any(pattern.match(line) and not line.endswith(".env.*") for line in lines)


def new_run_dir(root: Path) -> Path:
    folder = ensure_workspace(root) / "runs" / timestamp()
    folder.mkdir(parents=True, exist_ok=True)
    return folder
