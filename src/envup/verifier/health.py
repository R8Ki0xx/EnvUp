"""Decide whether the started containers actually work."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from envup.verifier.docker import ContainerState

STABLE_SECONDS = 15.0
POLL_SECONDS = 1.0


@dataclass
class ServiceCheck:
    name: str
    kind: str  # http | healthy | stable
    ports: list[int] = field(default_factory=list)


@dataclass
class HealthResult:
    ok: bool
    # service -> (reason, detail); reasons: exited, unhealthy, no_response, unstable, missing
    failures: dict[str, tuple[str, str]] = field(default_factory=dict)
    urls: dict[str, str] = field(default_factory=dict)


def published_ports(service: dict) -> list[int]:
    ports = []
    for item in service.get("ports") or []:
        if isinstance(item, dict):
            value = str(item.get("published", ""))
        else:
            text = str(item)
            if text.endswith("/udp"):
                continue
            parts = text.split("/")[0].split(":")
            value = parts[-2] if len(parts) > 1 else ""
        if value.isdigit():
            ports.append(int(value))
    return ports


def plan_checks(compose: dict) -> list[ServiceCheck]:
    checks = []
    for name, service in (compose.get("services") or {}).items():
        service = service or {}
        ports = published_ports(service)
        if service.get("healthcheck"):
            checks.append(ServiceCheck(name, "healthy", ports))
        elif ports:
            checks.append(ServiceCheck(name, "http", ports))
        else:
            checks.append(ServiceCheck(name, "stable"))
    return checks


def http_probe(port: int) -> int | None:
    """Status code of any HTTP answer on this machine's ``port``, else ``None``."""
    # Never go through a system proxy: its error page would look like success.
    with httpx.Client(trust_env=False, timeout=3.0, follow_redirects=False) as client:
        for host in ("localhost", "127.0.0.1"):
            try:
                with client.stream("GET", f"http://{host}:{port}/") as response:
                    return response.status_code
            except httpx.HTTPError:
                continue
    return None


def wait_healthy(
    checks: list[ServiceCheck],
    states: Callable[[], list[ContainerState]],
    timeout: float,
    *,
    probe: Callable[[int], int | None] = http_probe,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    on_ready: Callable[[str, str], None] | None = None,
    stable_seconds: float = STABLE_SECONDS,
) -> HealthResult:
    result = HealthResult(ok=False)
    pending = {check.name: check for check in checks}
    running_since: dict[str, float] = {}
    last_problem: dict[str, tuple[str, str]] = {}
    started = clock()

    def ready(name: str, detail: str) -> None:
        del pending[name]
        if on_ready:
            on_ready(name, detail)

    while True:
        current = {state.service: state for state in states()}
        for name, check in list(pending.items()):
            state = current.get(name)
            if state is None:
                last_problem[name] = ("missing", "")
                continue
            if state.state in ("exited", "dead", "restarting", "removing"):
                result.failures[name] = ("exited", str(state.exit_code))
                continue
            if state.state != "running":
                last_problem[name] = ("missing", state.state)
                continue
            if check.kind == "healthy":
                if state.health == "healthy":
                    ready(name, "healthy")
                elif state.health == "unhealthy":
                    result.failures[name] = ("unhealthy", "")
                else:
                    last_problem[name] = ("unhealthy", state.health)
            elif check.kind == "http":
                answers = {port: probe(port) for port in check.ports}
                answered = {port: code for port, code in answers.items() if code is not None}
                if answered:
                    port, code = next(iter(answered.items()))
                    result.urls[name] = f"http://localhost:{port}"
                    ready(name, f"HTTP {code}")
                else:
                    last_problem[name] = ("no_response", ", ".join(map(str, check.ports)))
            else:
                since = running_since.setdefault(name, clock())
                if clock() - since >= stable_seconds:
                    ready(name, "stable")
                else:
                    last_problem[name] = ("unstable", "")
        if result.failures:
            return result
        if not pending:
            break
        if clock() - started >= timeout:
            for name in pending:
                result.failures[name] = last_problem.get(name, ("missing", ""))
            return result
        sleep(POLL_SECONDS)

    # Everything answered; make sure nothing has crashed in the meantime.
    for state in states():
        if state.state in ("exited", "dead", "restarting"):
            result.failures[state.service] = ("exited", str(state.exit_code))
    result.ok = not result.failures
    return result
