"""``envup commit``: stage and commit the generated files, nothing else."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from envup.errors import EnvUpError
from envup.policy import HEADER_MARK
from envup.security import check_artifacts, is_secret_file

DEFAULT_MESSAGE = "chore: add envup environment files"
_NAMES = {"compose.yaml", "envup.yaml", "ENVUP.md", ".env.example", ".dockerignore"}
_ENVUP_IGNORES = {".env", ".envup/"}


@dataclass
class CommitPlan:
    files: list[str] = field(default_factory=list)
    env_tracked: bool = False
    gitignore_left_out: bool = False


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("git")
    if not executable:
        raise EnvUpError("git_missing")
    done = subprocess.run(
        [executable, "-c", "core.quotepath=false", *args],
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and done.returncode:
        detail = " ".join((done.stderr or done.stdout).split())[:400]
        raise EnvUpError("git_failed", detail=detail)
    return done


def _is_generated(path: Path) -> bool:
    name = path.name
    candidate = (
        name in _NAMES
        or name == "Dockerfile"
        or name.startswith("Dockerfile.")
        or path.parent.name == ".devcontainer"
    )
    if not candidate or is_secret_file(name) or not path.is_file() or path.is_symlink():
        return False
    text = path.read_text(encoding="utf-8", errors="replace")
    if name == ".env.example":
        # envup only appends to an existing file, so the mark can be further down.
        return HEADER_MARK in text
    return HEADER_MARK in "\n".join(text.splitlines()[:3])


def _changed(root: Path) -> list[str]:
    """Paths (relative to ``root``) that differ from HEAD or are untracked."""
    prefix = _git(root, "rev-parse", "--show-prefix").stdout.strip()
    output = _git(
        root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", "--", "."
    ).stdout
    paths = [entry[3:] for entry in output.split("\0") if len(entry) > 3]
    return [p.removeprefix(prefix) for p in paths]


def _gitignore_only_has_our_lines(root: Path) -> bool:
    current = (root / ".gitignore").read_text(encoding="utf-8", errors="replace").splitlines()
    previous = _git(root, "show", "HEAD:./.gitignore", check=False)
    before = previous.stdout.splitlines() if previous.returncode == 0 else []
    remaining = list(current)
    for line in before:
        if line not in remaining:
            return False
        remaining.remove(line)
    return all(line.strip() in _ENVUP_IGNORES or not line.strip() for line in remaining)


def plan_commit(root: Path) -> CommitPlan:
    root = root.resolve()
    inside = _git(root, "rev-parse", "--is-inside-work-tree", check=False)
    if inside.returncode or inside.stdout.strip() != "true":
        raise EnvUpError("not_a_git_repo")
    plan = CommitPlan()
    for relative in _changed(root):
        if relative == ".gitignore":
            if (root / relative).is_file() and _gitignore_only_has_our_lines(root):
                plan.files.append(relative)
            else:
                plan.gitignore_left_out = True
        elif _is_generated(root / relative):
            plan.files.append(relative)
    plan.files.sort()
    plan.env_tracked = bool(_git(root, "ls-files", "--", ".env", "*/.env").stdout.strip())
    return plan


def commit(root: Path, files: list[str], message: str = DEFAULT_MESSAGE) -> str:
    """Commit exactly ``files``; returns the short hash."""
    root = root.resolve()
    contents = {f: (root / f).read_text(encoding="utf-8", errors="replace") for f in files}
    findings = check_artifacts(contents)
    if findings:
        detail = "; ".join(f"{f.path}:{f.line} ({f.rule})" for f in findings[:8])
        raise EnvUpError("secret_in_commit", detail=detail)
    _git(root, "add", "--", *files)
    # Naming the paths keeps anything else that is already staged out of this commit.
    _git(root, "commit", "-m", message, "--", *files)
    return _git(root, "rev-parse", "--short", "HEAD").stdout.strip()
