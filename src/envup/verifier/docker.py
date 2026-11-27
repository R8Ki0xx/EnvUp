"""Thin wrapper around the ``docker`` and ``docker compose`` command line."""

from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from envup.errors import EXIT_DOCKER, EnvUpError


@dataclass
class CommandResult:
    returncode: int
    output: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


@dataclass
class ContainerState:
    service: str
    state: str
    exit_code: int = 0
    health: str = ""
    name: str = ""
    extra: dict = field(default_factory=dict)


def kill_tree(process: subprocess.Popen) -> None:
    """``docker compose`` starts plugin processes, so kill the whole group."""
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        process.kill()
    except OSError:
        pass


class DockerCLI:
    def __init__(self, executable: str | None = None):
        self.executable = executable or shutil.which("docker")

    # --- low level -----------------------------------------------------------

    def run(
        self, args: list[str], *, cwd: Path | None = None, timeout: float = 60
    ) -> CommandResult:
        """Run a short command and capture its output (stdout and stderr merged)."""
        return self.stream(args, cwd=cwd, timeout=timeout, keep=2000)

    def capture(
        self, args: list[str], *, cwd: Path | None = None, timeout: float = 60
    ) -> CommandResult:
        """Like :meth:`run` but only stdout, for machine readable output."""
        if not self.executable:
            raise EnvUpError("docker_missing", exit_code=EXIT_DOCKER)
        try:
            done = subprocess.run(
                [self.executable, *args],
                cwd=cwd,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return CommandResult(returncode=-1, timed_out=True)
        except OSError as error:
            return CommandResult(returncode=-1, output=str(error))
        stdout = done.stdout.decode("utf-8", errors="replace")
        if done.returncode:
            stdout += done.stderr.decode("utf-8", errors="replace")
        return CommandResult(returncode=done.returncode, output=stdout)

    def stream(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout: float = 600,
        on_line: Callable[[str], None] | None = None,
        keep: int = 400,
    ) -> CommandResult:
        """Run a command, forwarding each output line, and keep the last ``keep`` lines."""
        if not self.executable:
            raise EnvUpError("docker_missing", exit_code=EXIT_DOCKER)
        try:
            process = subprocess.Popen(
                [self.executable, *args],
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=os.name != "nt",
            )
        except OSError as error:
            return CommandResult(returncode=-1, output=str(error))

        lines: queue.Queue[bytes | None] = queue.Queue()

        def reader() -> None:
            assert process.stdout is not None
            for raw in iter(process.stdout.readline, b""):
                lines.put(raw)
            lines.put(None)

        threading.Thread(target=reader, daemon=True).start()
        tail: deque[str] = deque(maxlen=keep)
        deadline = time.monotonic() + max(timeout, 0)
        timed_out = False
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    raw = lines.get(timeout=min(remaining, 1.0))
                except queue.Empty:
                    continue
                if raw is None:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                tail.append(line)
                if on_line:
                    on_line(line)
        except BaseException:
            kill_tree(process)
            raise
        if timed_out:
            kill_tree(process)
        try:
            returncode = process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            kill_tree(process)
            returncode = -1
        return CommandResult(returncode=returncode, output="\n".join(tail), timed_out=timed_out)

    # --- information ------------------------------------------------------------

    def info(self) -> dict | None:
        """``docker info`` as a dict, ``None`` when the daemon cannot be reached."""
        result = self.capture(["info", "--format", "{{json .}}"], timeout=40)
        if not result.ok:
            return None
        try:
            data = json.loads(result.output)
        except json.JSONDecodeError:
            return None
        return data if data.get("ServerVersion") else None

    def compose_version(self) -> str | None:
        result = self.capture(["compose", "version", "--short"], timeout=30)
        return result.output.strip().lstrip("v") if result.ok else None

    def require(self) -> dict:
        """Fail with exit code 2 unless Docker and Compose are usable."""
        if not self.executable:
            raise EnvUpError("docker_missing", exit_code=EXIT_DOCKER)
        data = self.info()
        if data is None:
            raise EnvUpError("docker_not_running", exit_code=EXIT_DOCKER, detail="")
        if self.compose_version() is None:
            raise EnvUpError("compose_missing", exit_code=EXIT_DOCKER)
        return data

    # --- compose ----------------------------------------------------------------

    @staticmethod
    def compose_args(files: list[Path], project: str | None, *args: str) -> list[str]:
        command = ["compose"]
        for path in files:
            command += ["-f", str(path)]
        if project:
            command += ["-p", project]
        return [*command, *args]

    def containers(
        self, files: list[Path], project: str | None, cwd: Path
    ) -> list[ContainerState]:
        args = self.compose_args(files, project, "ps", "-a", "--format", "json")
        result = self.capture(args, cwd=cwd, timeout=60)
        if not result.ok:
            return []
        return parse_ps(result.output)


def parse_ps(output: str) -> list[ContainerState]:
    """Compose prints either a JSON array or one JSON object per line."""
    text = output.strip()
    records: list[dict] = []
    if text.startswith("["):
        try:
            records = json.loads(text)
        except json.JSONDecodeError:
            records = []
    else:
        for line in text.splitlines():
            if line.lstrip().startswith("{"):
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return [
        ContainerState(
            service=str(r.get("Service", "")),
            state=str(r.get("State", "")).lower(),
            exit_code=int(r.get("ExitCode") or 0),
            health=str(r.get("Health", "")),
            name=str(r.get("Name", "")),
        )
        for r in records
    ]
