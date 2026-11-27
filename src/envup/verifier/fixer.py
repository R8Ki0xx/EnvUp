"""The verify / repair loop."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from envup.console import Output
from envup.i18n import t
from envup.llm.redact import redact
from envup.verifier.diagnose import diagnose
from envup.verifier.session import Attempt, VerifySession

KEY_LINES = 30


@dataclass
class Repair:
    """What a repairer did about one failed attempt."""

    applied: list[str] = field(default_factory=list)
    explanation: str = ""
    source_issue: bool = False
    suggestions: list[str] = field(default_factory=list)


class Repairer(Protocol):
    def repair(self, session: VerifySession, attempt: Attempt) -> Repair:
        """Change generated files so that the next attempt can succeed."""


@dataclass
class VerifyResult:
    ok: bool
    attempts: list[Attempt]
    run_dir: Path
    project: str
    kept: bool = False
    cause: str = ""
    explanation: str = ""
    source_issue: bool = False
    suggestions: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    urls: dict[str, str] = field(default_factory=dict)

    def as_dict(self, root: Path) -> dict:
        last = self.attempts[-1]
        return {
            "ok": self.ok,
            "attempts": len(self.attempts),
            "run_dir": self.run_dir.relative_to(root).as_posix(),
            "kept": self.kept,
            "project": self.project,
            "urls": self.urls,
            "changed_files": self.changed_files,
            "failure": last.failure.as_dict() if last.failure else None,
            "cause": self.cause,
            "explanation": self.explanation,
            "source_issue": self.source_issue,
            "suggestions": self.suggestions,
        }


def key_log_lines(log: str, limit: int = KEY_LINES) -> list[str]:
    """The end of the log, preceded by earlier lines that mention an error."""
    lines = [line for line in log.splitlines() if line.strip()]
    tail = lines[-limit:]
    words = ("error", "exception", "failed", "fatal", "not found", "denied")
    earlier = [
        line for line in lines[:-limit] if any(word in line.lower() for word in words)
    ][-8:]
    return earlier + tail


def report_failure(out: Output, attempt: Attempt) -> str:
    """Print stage and key log lines; return the rule based cause key."""
    failure = attempt.failure
    assert failure is not None
    stage = t(f"verify.stage.{failure.stage}")
    kind = "verify.timed_out" if failure.reason == "timeout" else "verify.failed_at"
    out.fail(t(kind, stage=stage))
    for service, message in failure.services.items():
        out.fail(f"{service}: {message}")
    lines = key_log_lines(redact(failure.log))
    if lines:
        out.text(t("verify.key_log"), "bold")
        for line in lines:
            out.text(f"    {line}", "dim")
    return diagnose(failure.log, failure.stage, failure.reason)


def verify_loop(
    session: VerifySession,
    *,
    repairer: Repairer | None = None,
    max_retries: int = 3,
) -> VerifyResult:
    """Attempt, repair, attempt again. The environment is torn down unless ``keep``."""
    out = session.out
    attempts: list[Attempt] = []
    changed: list[str] = []
    repair = Repair()
    cause = ""
    ok = False
    try:
        while True:
            number = len(attempts) + 1
            if number > 1:
                out.step(t("verify.retry", number=number - 1, total=max_retries))
            attempt = session.attempt(number)
            attempts.append(attempt)
            if attempt.ok:
                ok = True
                break
            cause = report_failure(out, attempt)
            if repairer is None or len(attempts) > max_retries:
                break
            repair = repairer.repair(session, attempt)
            if not repair.applied:
                break
            changed += [p for p in repair.applied if p not in changed]
            session.down()
    finally:
        if not session.keep:
            out.step(t("verify.step.down"))
            session.down()

    result = VerifyResult(
        ok=ok,
        attempts=attempts,
        run_dir=session.run_dir,
        project=session.project,
        kept=session.keep,
        cause="" if ok else cause,
        explanation="" if ok else repair.explanation,
        source_issue=not ok and repair.source_issue,
        suggestions=[] if ok else repair.suggestions,
        changed_files=changed,
        urls=attempts[-1].urls if ok else {},
    )
    summary = json.dumps(result.as_dict(session.root), indent=2, ensure_ascii=False)
    (session.run_dir / "summary.json").write_text(
        redact(summary) + "\n", encoding="utf-8", newline="\n"
    )
    return result


def print_result(out: Output, result: VerifyResult, root: Path) -> None:
    if result.ok:
        out.success(t("verify.passed", attempts=len(result.attempts)))
        for service, url in result.urls.items():
            out.info(f"    {service}: {url}")
        if result.changed_files:
            out.warn(t("verify.files_changed", files=", ".join(result.changed_files)))
    else:
        out.fail(t("verify.gave_up", attempts=len(result.attempts)))
        if result.source_issue:
            out.warn(t("verify.source_issue"))
        if result.explanation:
            out.text(t("verify.llm_explanation", text=result.explanation))
        if result.cause:
            out.text(t("verify.likely_cause", text=t(f"verify.cause.{result.cause}.why")))
            out.text(t("verify.advice", text=t(f"verify.cause.{result.cause}.next")), "cyan")
        for suggestion in result.suggestions:
            out.text(f"  - {suggestion}", "cyan")
    if result.kept:
        out.warn(t("verify.kept", project=result.project))
    out.info(t("verify.logs_at", path=result.run_dir.relative_to(root).as_posix()))
