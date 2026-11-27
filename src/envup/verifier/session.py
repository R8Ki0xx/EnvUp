"""One verification run: build, start, health check, tear down."""

from __future__ import annotations

import json
import socket
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from envup.console import Output
from envup.doctor import port_in_use
from envup.errors import EnvUpError
from envup.i18n import t
from envup.llm.redact import redact
from envup.verifier.docker import DockerCLI
from envup.verifier.health import HealthResult, plan_checks, published_ports, wait_healthy
from envup.workspace import new_run_dir

LOG_LINES = 150
MAX_HEALTH_WAIT = 180.0
VERIFY_SUFFIX = "-envup-verify"


@dataclass
class Failure:
    stage: str  # config | build | up | health
    reason: str  # failed | timeout | exited | no_response | unhealthy | unstable | missing
    log: str
    services: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Attempt:
    number: int
    directory: Path
    failure: Failure | None
    seconds: float = 0.0
    urls: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.failure is None


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("0.0.0.0", 0))
        return probe.getsockname()[1]


class VerifySession:
    def __init__(
        self,
        root: Path,
        out: Output,
        *,
        docker: DockerCLI | None = None,
        timeout: float = 600,
        keep: bool = False,
    ):
        self.root = root.resolve()
        self.out = out
        self.docker = docker or DockerCLI()
        self.timeout = timeout
        self.keep = keep
        self.compose_file = self.root / "compose.yaml"
        if not self.compose_file.is_file():
            raise EnvUpError("no_compose")
        self.docker.require()
        self.run_dir = new_run_dir(self.root)
        self.files: list[Path] = [self.compose_file]
        self.project = ""
        self._started = False

    # --- helpers ------------------------------------------------------------

    def load_compose(self) -> dict:
        try:
            data = YAML(typ="safe").load(self.compose_file.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, YAMLError) as error:
            raise ValueError(str(error)) from error
        if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
            raise ValueError("compose.yaml has no services")
        return data

    def _args(self, *args: str) -> list[str]:
        return self.docker.compose_args(self.files, self.project, *args)

    def _remap_busy_ports(self, compose: dict, directory: Path) -> dict:
        """Publish occupied ports somewhere else, for this verification only."""
        override: dict[str, list[tuple[int, str]]] = {}
        mapped = json.loads(json.dumps(compose, default=str))
        for name, service in compose["services"].items():
            entries, changed = [], False
            for item in (service or {}).get("ports") or []:
                if isinstance(item, dict):
                    host, container = str(item.get("published", "")), str(item.get("target", ""))
                else:
                    parts = str(item).split(":")
                    host, container = (parts[-2], parts[-1]) if len(parts) > 1 else ("", parts[0])
                if host.isdigit() and port_in_use(int(host)):
                    replacement = free_port()
                    self.out.warn(t("verify.port_remapped", port=host, new=replacement, service=name))
                    host, changed = str(replacement), True
                entries.append(f"{host}:{container}" if host else container)
            if changed:
                override[name] = entries
                mapped["services"][name]["ports"] = entries
        if override:
            lines = ["services:"]
            for name, entries in override.items():
                lines += [f"  {name}:", "    ports: !override"]
                lines += [f"      - {json.dumps(entry)}" for entry in entries]
            path = directory / "ports.override.yaml"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            self.files = [self.compose_file, path]
        return mapped

    def _logs(self) -> str:
        result = self.docker.run(
            self._args("logs", "--no-color", "--tail", str(LOG_LINES)), cwd=self.root, timeout=60
        )
        return result.output

    def _save(self, directory: Path, name: str, text: str) -> None:
        (directory / name).write_text(redact(text) + "\n", encoding="utf-8", newline="\n")

    @staticmethod
    def _tail(text: str) -> str:
        # Redacted here, so the failure object never carries secrets around.
        return redact("\n".join(text.splitlines()[-LOG_LINES:]))

    # --- the run ------------------------------------------------------------

    def attempt(self, number: int) -> Attempt:
        directory = self.run_dir / f"round-{number}"
        directory.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        failure, health = self._attempt(directory, started + self.timeout)
        result = Attempt(
            number=number,
            directory=directory,
            failure=failure,
            seconds=round(time.monotonic() - started, 1),
            urls=health.urls if health else {},
        )
        summary = {
            "ok": result.ok,
            "seconds": result.seconds,
            "failure": failure.as_dict() if failure else None,
            "urls": result.urls,
        }
        self._save(directory, "result.json", json.dumps(summary, indent=2, ensure_ascii=False))
        return result

    def _attempt(
        self, directory: Path, deadline: float
    ) -> tuple[Failure | None, HealthResult | None]:
        def remaining() -> float:
            return deadline - time.monotonic()

        def on_line(line: str) -> None:
            self.out.stream(line)

        self.files = [self.compose_file]
        try:
            compose = self.load_compose()
        except ValueError as error:
            return Failure("config", "failed", redact(str(error))), None
        base = str(compose.get("name") or "envup")
        self.project = f"{base}{VERIFY_SUFFIX}"
        checked = self.docker.run(self._args("config", "--quiet"), cwd=self.root, timeout=60)
        if not checked.ok:
            self._save(directory, "config.log", checked.output)
            return Failure("config", "failed", self._tail(checked.output)), None
        compose = self._remap_busy_ports(compose, directory)

        # From here on there may be something to clean up.
        self._started = True
        self.out.step(t("verify.step.build"))
        build = self.docker.stream(
            ["compose", "--progress", "plain", *self._args("build")[1:]],
            cwd=self.root,
            timeout=remaining(),
            on_line=on_line,
        )
        self._save(directory, "build.log", build.output)
        if not build.ok:
            reason = "timeout" if build.timed_out else "failed"
            return Failure("build", reason, self._tail(build.output)), None

        self.out.step(t("verify.step.up"))
        up = self.docker.stream(
            self._args("up", "-d", "--no-build"),
            cwd=self.root,
            timeout=remaining(),
            on_line=on_line,
        )
        self._save(directory, "up.log", up.output)
        if not up.ok:
            logs = self._logs()
            self._save(directory, "containers.log", logs)
            reason = "timeout" if up.timed_out else "failed"
            return Failure("up", reason, self._tail(up.output + "\n" + logs)), None

        self.out.step(t("verify.step.health"))
        health = wait_healthy(
            plan_checks(compose),
            lambda: self.docker.containers(self.files, self.project, self.root),
            max(min(remaining(), MAX_HEALTH_WAIT), 1.0),
            on_ready=lambda name, detail: self.out.success(
                t("verify.service_ready", service=name, detail=detail)
            ),
        )
        logs = self._logs()
        self._save(directory, "containers.log", logs)
        if health.ok:
            return None, health
        services = {
            name: t(f"verify.reason.{reason}", detail=detail)
            for name, (reason, detail) in health.failures.items()
        }
        reason = next(iter(health.failures.values()))[0]
        return Failure("health", reason, self._tail(logs), services), health

    def down(self) -> None:
        """Remove the containers and volumes of the verification project."""
        if not self._started:
            return
        self.docker.run(
            self._args("down", "--volumes", "--remove-orphans"), cwd=self.root, timeout=180
        )
        self._started = False

    def ports_of(self, compose: dict) -> list[int]:
        return [
            port
            for service in compose.get("services", {}).values()
            for port in published_ports(service or {})
        ]
