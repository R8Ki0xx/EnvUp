"""Repairers: a built in platform rule, and the LLM."""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable
from pathlib import Path

from envup.console import Output
from envup.errors import EnvUpError
from envup.generator.render import build_files
from envup.generator.spec import SPEC_NAME, load_spec
from envup.i18n import get_lang, t
from envup.llm.client import LLMClient
from envup.llm.prompts import (
    MAX_LOG_CHARS,
    REPAIR_SYSTEM,
    RepairResponse,
    directory_tree,
    profile_summary,
    section,
)
from envup.policy import (
    HEADER_MARK,
    check_compose_policy,
    check_dockerfile_policy,
    check_dockerignore_policy,
    check_spec_policy,
    execution_changes,
    with_header,
)
from envup.scanner import ProjectFiles, scan
from envup.verifier.fixer import Repair
from envup.verifier.session import Attempt, VerifySession

COMPOSE_NAME = "compose.yaml"


def _read(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return ""


def editable_files(root: Path) -> dict[str, str]:
    """Files envup generated and an automatic repair may change.

    A file qualifies by name *and* by carrying the generation header, so a
    Dockerfile the developer wrote is never touched.
    """
    names = [COMPOSE_NAME, SPEC_NAME]
    if (root / SPEC_NAME).is_file():
        folders = []
        try:
            spec = load_spec(root / SPEC_NAME)
            folders = [s.path for s in spec.services.values()]
            services = list(spec.services)
        except EnvUpError:
            services = []
        for folder in dict.fromkeys(folders):
            prefix = "" if folder == "." else f"{folder}/"
            names += [f"{prefix}Dockerfile", f"{prefix}.dockerignore"]
            names += [f"{prefix}Dockerfile.{service}" for service in services]
    result = {}
    for name in names:
        path = root / name
        if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root):
            content = _read(path)
            if HEADER_MARK in content.split("\n", 1)[0]:
                result[name] = content
    return result


def policy_problems(name: str, content: str, previous: str, stage: str = "runtime") -> list[str]:
    file_name = name.rsplit("/", 1)[-1]
    if name == COMPOSE_NAME:
        return check_compose_policy(content, previous)
    if name == SPEC_NAME:
        return check_spec_policy(content, previous)
    if file_name == ".dockerignore":
        return check_dockerignore_policy(content, previous)
    if file_name.startswith("Dockerfile"):
        required = stage if re.search(rf"\bAS\s+{stage}\b", previous, re.IGNORECASE) else "runtime"
        return check_dockerfile_policy(content, required_stage=required)
    return ["this file may not be changed"]


def unified_diff(name: str, old: str, new: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{name}",
            tofile=f"b/{name}",
        )
    )


def show_diff(out: Output, diff: str) -> None:
    for line in diff.rstrip("\n").splitlines():
        style = None
        if line.startswith("+") and not line.startswith("+++"):
            style = "green"
        elif line.startswith("-") and not line.startswith("---"):
            style = "red"
        elif line.startswith("@@"):
            style = "cyan"
        out.text(line, style)


class AutoRepairer:
    """Apply known fixes first; ask the LLM when one is configured."""

    def __init__(
        self,
        client: LLMClient | None = None,
        *,
        announce: Callable[[], None] | None = None,
        approve: Callable[[], bool] | None = None,
    ):
        """``approve`` decides about LLM edits that change what gets executed.

        Without it (nobody to ask) such edits are not applied.
        """
        self.client = client
        self.announce = announce
        self.approve = approve
        self.history: list[str] = []
        self._tried: set[tuple[str, str]] = set()
        self._profile_text: str | None = None

    def repair(self, session: VerifySession, attempt: Attempt) -> Repair:
        assert attempt.failure is not None
        fixed = self._platform_rule(session, attempt)
        if fixed.applied:
            return fixed
        if self.client is None:
            session.out.warn(t("llm.not_configured"))
            return Repair()
        try:
            return self._ask_llm(session, attempt)
        except EnvUpError as error:
            session.out.warn(t("llm.repair_failed", reason=error.what))
            if error.next_step:
                session.out.text(f"    {error.next_step}", "cyan")
            return Repair()

    # --- applying ------------------------------------------------------------

    @staticmethod
    def _show(session: VerifySession, changes: dict[str, tuple[str, str]]) -> str:
        diffs = []
        for name, (old, new) in changes.items():
            diff = unified_diff(name, old, new)
            diffs.append(diff)
            session.out.step(t("llm.changing", path=name))
            show_diff(session.out, diff)
        return "".join(diffs)

    def _write(
        self,
        session: VerifySession,
        attempt: Attempt,
        changes: dict[str, tuple[str, str]],
        diff: str,
    ) -> list[str]:
        """Keep the originals in the run folder, then write the new contents."""
        for name, (old, _) in changes.items():
            backup = attempt.directory / "before" / name
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_bytes(old.encode("utf-8"))
        (attempt.directory / "changes.diff").write_text(diff, encoding="utf-8", newline="\n")
        for name, (_, new) in changes.items():
            (session.root / name).write_bytes(new.encode("utf-8"))
            self._tried.add((name, new))
        self.history.append(diff)
        return list(changes)

    def _apply(
        self, session: VerifySession, attempt: Attempt, changes: dict[str, tuple[str, str]]
    ) -> list[str]:
        return self._write(session, attempt, changes, self._show(session, changes))

    def _refusal(
        self,
        session: VerifySession,
        attempt: Attempt,
        changes: dict[str, tuple[str, str]],
        diff: str,
    ) -> str | None:
        """Ask about edits that change commands; return why they were not applied."""
        sensitive = [
            item
            for name, (old, new) in changes.items()
            for item in execution_changes(name, old, new)
        ]
        if not sensitive:
            return None
        session.out.warn(t("llm.command_changes", items=", ".join(sensitive)))
        if self.approve is not None and self.approve():
            return None
        proposed = attempt.directory / "proposed.diff"
        proposed.write_text(diff, encoding="utf-8", newline="\n")
        key = "llm.commands_need_terminal" if self.approve is None else "llm.commands_declined"
        message = t(key, path=proposed.relative_to(session.root).as_posix())
        session.out.warn(message)
        return message

    def _platform_rule(self, session: VerifySession, attempt: Attempt) -> Repair:
        """An image without arm64 support: ask Docker to emulate amd64."""
        log = attempt.failure.log if attempt.failure else ""
        if not re.search(r"no matching manifest for linux/arm64", log):
            return Repair()
        content = editable_files(session.root).get(COMPOSE_NAME)
        if content is None:
            return Repair()
        try:
            services = session.load_compose()["services"]
        except ValueError:
            return Repair()
        lines = content.split("\n")
        for name, service in services.items():
            image = str((service or {}).get("image", ""))
            if not image or "platform" in service or image.split(":")[0] not in log:
                continue
            for index, line in enumerate(lines):
                if line.rstrip() == f"  {name}:":
                    lines.insert(index + 1, "    platform: linux/amd64   # 该镜像没有 arm64 版本")
                    break
        updated = "\n".join(lines)
        if updated == content:
            return Repair()
        applied = self._apply(session, attempt, {COMPOSE_NAME: (content, updated)})
        return Repair(applied=applied, explanation=t("verify.cause.platform.why"))

    # --- LLM --------------------------------------------------------------------

    def _context(self, session: VerifySession, attempt: Attempt, rejected: list[str]) -> str:
        files = ProjectFiles(session.root)
        if self._profile_text is None:
            self._profile_text = profile_summary(scan(session.root))
        failure = attempt.failure
        assert failure is not None
        parts = [
            section(
                "failure",
                f"stage: {failure.stage}\nreason: {failure.reason}\n"
                + "\n".join(f"{k}: {v}" for k, v in failure.services.items()),
            ),
            section("error log", failure.log, MAX_LOG_CHARS),
        ]
        for name, content in editable_files(session.root).items():
            parts.append(section(f"file {name}", content))
        parts.append(section("project profile", self._profile_text))
        parts.append(section("directory tree", directory_tree(files)))
        if self.history:
            parts.append(section("previous attempts", "\n".join(self.history), MAX_LOG_CHARS))
        if rejected:
            parts.append(section("rejected changes", "\n".join(rejected)))
        return "\n\n".join(parts)

    def _ask_llm(self, session: VerifySession, attempt: Attempt) -> Repair:
        assert self.client is not None
        if self.announce:
            self.announce()
        language = "Simplified Chinese" if get_lang() == "zh" else "English"
        system = REPAIR_SYSTEM.replace("{language}", language)
        rejected: list[str] = []
        for round_number in (1, 2):
            session.out.step(t("llm.asking"))
            answer = self.client.ask(
                system,
                self._context(session, attempt, rejected),
                RepairResponse,
                log_dir=attempt.directory,
                name=f"llm{round_number}",
            )
            session.out.text(t("verify.llm_explanation", text=answer.diagnosis))
            result = Repair(
                explanation=answer.diagnosis,
                source_issue=answer.is_source_issue,
                suggestions=answer.suggestions,
            )
            if answer.is_source_issue and not answer.changes:
                return result
            changes, problems = self._vet(session.root, answer)
            for problem in problems:
                session.out.warn(t("llm.rejected", problem=problem))
            rejected += problems
            if changes:
                changes = self._follow_spec(session.root, changes)
                for change in answer.changes:
                    if change.path in changes and change.reason:
                        session.out.info(f"{change.path}: {change.reason}")
                diff = self._show(session, changes)
                refused = self._refusal(session, attempt, changes, diff)
                if refused:
                    result.suggestions = [*answer.suggestions, refused]
                else:
                    result.applied = self._write(session, attempt, changes, diff)
                return result
            if not problems:
                return result
        return result

    def _vet(
        self, root: Path, answer: RepairResponse
    ) -> tuple[dict[str, tuple[str, str]], list[str]]:
        current = editable_files(root)
        stages: dict[str, str] = {}
        try:
            spec = load_spec(root / SPEC_NAME)
            stages = {s.path: s.stage for s in spec.services.values()}
        except EnvUpError:
            pass
        changes: dict[str, tuple[str, str]] = {}
        problems: list[str] = []
        for change in answer.changes:
            name = change.path.replace("\\", "/").removeprefix("./")
            if name not in current:
                problems.append(f"{name}: {t('llm.not_editable')}")
                continue
            content = with_header(change.content)
            if content == current[name]:
                problems.append(f"{name}: {t('llm.no_difference')}")
                continue
            if (name, content) in self._tried:
                problems.append(f"{name}: {t('llm.repeated')}")
                continue
            folder = name.rsplit("/", 1)[0] if "/" in name else "."
            found = policy_problems(name, content, current[name], stages.get(folder, "runtime"))
            if found:
                problems.append(f"{name}: {'; '.join(found[:4])}")
                continue
            changes[name] = (current[name], content)
        return changes, problems

    @staticmethod
    def _follow_spec(
        root: Path, changes: dict[str, tuple[str, str]]
    ) -> dict[str, tuple[str, str]]:
        """When only envup.yaml changed, regenerate what is derived from it."""
        if list(changes) != [SPEC_NAME]:
            return changes
        old, new = changes[SPEC_NAME]
        current = editable_files(root)
        path = root / SPEC_NAME
        path.write_bytes(new.encode("utf-8"))
        try:
            for item in build_files(root, load_spec(path), "docker"):
                before = current.get(item.path)
                if before is not None and item.path != SPEC_NAME and before != item.content:
                    changes[item.path] = (before, item.content)
        except EnvUpError:
            pass
        finally:
            path.write_bytes(old.encode("utf-8"))
        return changes
