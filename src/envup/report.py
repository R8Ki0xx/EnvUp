"""Human readable rendering of scan and doctor results."""

from __future__ import annotations

from rich.markup import escape
from rich.table import Table

from envup.console import Output
from envup.doctor import Check
from envup.i18n import t
from envup.models import LOW_CONFIDENCE, Finding, ProjectProfile


def _percent(confidence: float) -> str:
    return f"{confidence:.0%}"


def print_profile(out: Output, profile: ProjectProfile) -> None:
    any_low = False
    if profile.services:
        out.print(f"[bold]{escape(t('scan.title.services'))}[/bold]")
    for service in profile.services:
        table = Table(
            title=escape(t("scan.service", name=service.name, path=service.path)),
            title_justify="left",
            show_lines=False,
        )
        for column in ("field", "value", "confidence", "evidence"):
            table.add_column(escape(t(f"scan.col.{column}")), overflow="fold")
        version = service.runtime_version
        rows: list[tuple[str, str, Finding | None]] = [
            ("language", service.language, service.findings.get("language")),
            (
                "runtime_version",
                version.value,
                Finding(confidence=version.confidence, evidence=version.evidence),
            ),
            ("framework", service.framework, service.findings.get("framework")),
            ("package_manager", service.package_manager or "", service.findings.get("package_manager")),
            ("start_command", service.start_command or "", service.findings.get("start_command")),
            ("ports", ", ".join(map(str, service.ports)), service.findings.get("ports")),
            ("env_vars", ", ".join(service.env_vars), service.findings.get("env_vars")),
        ]
        for field, value, finding in rows:
            low = finding is not None and finding.confidence < LOW_CONFIDENCE
            any_low = any_low or low
            table.add_row(
                escape(t(f"scan.field.{field}")),
                escape(value or t("scan.none")),
                _percent(finding.confidence) if finding else "",
                escape(finding.evidence if finding else ""),
                style="yellow" if low else None,
            )
        out.print(table)

    if profile.dependencies:
        table = Table(title=escape(t("scan.title.dependencies")), title_justify="left")
        for column in ("type", "version", "confidence", "evidence", "used_by"):
            table.add_column(escape(t(f"scan.col.{column}")), overflow="fold")
        for dependency in profile.dependencies:
            low = dependency.confidence < LOW_CONFIDENCE
            any_low = any_low or low
            table.add_row(
                dependency.type,
                dependency.version,
                _percent(dependency.confidence),
                escape(dependency.evidence),
                escape(", ".join(dependency.used_by)),
                style="yellow" if low else None,
            )
        out.print(table)

    if any_low:
        out.text(t("scan.low_confidence"), "yellow")
    for warning in profile.warnings:
        out.warn(warning)


def print_checks(out: Output, checks: list[Check]) -> None:
    printers = {"ok": out.success, "warn": out.warn, "fail": out.fail, "info": out.info}
    for check in checks:
        printers[check.status](check.message)
        if check.hint:
            out.text(f"    {check.hint}", "dim")
    statuses = {check.status for check in checks}
    if "fail" in statuses:
        out.fail(t("doctor.summary_fail"))
    elif "warn" in statuses:
        out.warn(t("doctor.summary_warn"))
    else:
        out.success(t("doctor.summary_ok"))
