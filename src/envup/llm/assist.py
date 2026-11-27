"""LLM help during generation: complete weak detections, cover unknown stacks."""

from __future__ import annotations

import json
import re
from pathlib import Path

from envup.console import Output
from envup.errors import EnvUpError
from envup.i18n import t
from envup.llm.client import LLMClient
from envup.llm.prompts import (
    COMPLETE_SYSTEM,
    DISCOVER_SYSTEM,
    DOCKERFILE_SYSTEM,
    CompletionResponse,
    DiscoveryResponse,
    DockerfileResponse,
    directory_tree,
    profile_summary,
    section,
)
from envup.models import LOW_CONFIDENCE, Detected, Finding, ProjectProfile, ServiceProfile, ServiceSpec
from envup.policy import check_dockerfile_policy, with_header
from envup.scanner import ProjectFiles, sanitize_name

LLM_CONFIDENCE = 0.7
_RUNTIME = re.compile(r"\d[\w.\-]*")


def _single_line(value: str | None) -> str | None:
    if value is None or not value.strip() or "\n" in value.strip():
        return None
    return value.strip()


def _valid_ports(ports: list[int] | None) -> list[int] | None:
    if ports is None or not all(0 < p < 65536 for p in ports):
        return None
    return ports


class Assistant:
    def __init__(self, client: LLMClient, out: Output):
        self.client = client
        self.out = out
        self._announced = False

    def announce(self) -> None:
        """Say once what leaves this machine."""
        if not self._announced:
            self._announced = True
            self.out.info(t("llm.sending", model=self.client.model))

    # --- profile completion -------------------------------------------------

    def complete_profile(self, root: Path, profile: ProjectProfile) -> ProjectProfile:
        """Improve low confidence fields; failures only produce a warning."""
        try:
            if not profile.services:
                return self._discover(root, profile)
            weak = {
                s.name: s.low_confidence_fields()
                for s in profile.services
                if s.low_confidence_fields()
            }
            if not weak:
                return profile
            self.announce()
            files = ProjectFiles(root)
            user = "\n\n".join(
                [
                    section("fields to improve", json.dumps(weak)),
                    section("project profile", profile_summary(profile)),
                    section("directory tree", directory_tree(files)),
                ]
            )
            answer = self.client.ask(COMPLETE_SYSTEM, user, CompletionResponse)
        except EnvUpError as error:
            self.out.warn(t("llm.completion_failed", reason=error.what))
            return profile
        completed = profile.model_copy(deep=True)
        by_name = {s.name: s for s in completed.services}
        for item in answer.services:
            service = by_name.get(item.name)
            if service is None or item.name not in weak:
                continue
            for field in self._apply(service, item, weak[item.name]):
                self.out.info(t("llm.completed_field", service=service.name, field=field))
        return completed

    @staticmethod
    def _apply(service: ServiceProfile, item, fields: list[str]) -> list[str]:
        """Copy only the weak fields, and only values that pass validation."""
        done = []
        if "runtime_version" in fields and item.runtime_version:
            if _RUNTIME.fullmatch(item.runtime_version):
                service.runtime_version = Detected(
                    value=item.runtime_version, confidence=LLM_CONFIDENCE, evidence="llm"
                )
                done.append("runtime_version")
        values = {
            "framework": _single_line(item.framework),
            "start_command": _single_line(item.start_command),
            "ports": _valid_ports(item.ports),
        }
        for field, value in values.items():
            if field in fields and value is not None:
                setattr(service, field, value)
                service.findings[field] = Finding(confidence=LLM_CONFIDENCE, evidence="llm")
                done.append(field)
        if "start_command" in done and item.build_command:
            service.build_command = _single_line(item.build_command)
        return done

    def _discover(self, root: Path, profile: ProjectProfile) -> ProjectProfile:
        self.announce()
        files = ProjectFiles(root)
        user = section("directory tree", directory_tree(files))
        answer = self.client.ask(DISCOVER_SYSTEM, user, DiscoveryResponse)
        result = profile.model_copy(deep=True)
        used: set[str] = set()
        for item in answer.services:
            name = sanitize_name(item.name)
            path = item.path.strip("/") or "."
            inside = path == "." or path in files.dirs
            start = _single_line(item.start_command)
            if name in used or not inside or not start or not _RUNTIME.fullmatch(item.runtime_version):
                continue
            used.add(name)
            guess = Finding(confidence=LOW_CONFIDENCE - 0.1, evidence="llm")
            result.services.append(
                ServiceProfile(
                    name=name,
                    path=path,
                    language=sanitize_name(item.language),
                    runtime_version=Detected(
                        value=item.runtime_version, confidence=guess.confidence, evidence="llm"
                    ),
                    framework=sanitize_name(item.framework, "generic"),
                    build_command=_single_line(item.build_command),
                    start_command=start,
                    ports=_valid_ports(item.ports) or [],
                    findings={"start_command": guess},
                )
            )
        return result

    # --- Dockerfile fallback ---------------------------------------------------

    def dockerfile_fallback(self, root: Path):
        def fallback(name: str, service: ServiceSpec) -> str:
            self.announce()
            self.out.info(t("llm.writing_dockerfile", service=name))
            files = ProjectFiles(root)
            user = "\n\n".join(
                [
                    section("service", json.dumps({"name": name, **service.model_dump()})),
                    section("directory tree", directory_tree(files)),
                ]
            )
            problems: list[str] = []
            for _ in range(2):
                extra = section("rejected because", "\n".join(problems)) if problems else ""
                answer = self.client.ask(
                    DOCKERFILE_SYSTEM, f"{user}\n\n{extra}", DockerfileResponse
                )
                content = with_header(answer.dockerfile)
                problems = check_dockerfile_policy(content, required_stage=service.stage)
                if not problems:
                    return content
            raise EnvUpError("llm_unsafe_dockerfile", service=name, detail="; ".join(problems[:4]))

        return fallback
