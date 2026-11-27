"""``envup doctor``: is this machine able to run the environment?"""

from __future__ import annotations

import platform
import re
import shutil
import socket
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from envup.i18n import t
from envup.images import amd64_only
from envup.verifier.docker import DockerCLI

MIN_COMPOSE = (2, 24)
LOW_DISK_GB = 10
COMMON_PORTS = (3000, 5000, 5173, 8000, 8080, 3306, 5432, 6379, 27017)


@dataclass
class Check:
    name: str
    status: str  # ok | warn | fail | info
    message: str
    hint: str = ""

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


def normalise_arch(machine: str) -> str:
    lower = machine.lower()
    if lower in ("amd64", "x86_64", "x64"):
        return "amd64"
    if lower in ("arm64", "aarch64"):
        return "arm64"
    return lower or "unknown"


def port_in_use(port: int) -> bool:
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as client:
                client.settimeout(0.3)
                if client.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            continue
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            if sys.platform != "win32":
                server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("0.0.0.0", port))
    except OSError:
        return True
    return False


def _compose_data(root: Path) -> dict:
    path = root / "compose.yaml"
    if not path.is_file():
        return {}
    try:
        data = YAML(typ="safe").load(path.read_text(encoding="utf-8"))
    except (OSError, YAMLError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _published_ports(compose: dict) -> list[int]:
    ports = []
    for service in (compose.get("services") or {}).values():
        for item in (service or {}).get("ports") or []:
            if isinstance(item, dict):
                value = str(item.get("published", ""))
            else:
                parts = str(item).split("/")[0].split(":")
                value = parts[-2] if len(parts) > 1 else ""
            if value.isdigit():
                ports.append(int(value))
    return ports


def _version_tuple(text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", text)[:3])


def run_checks(root: Path, docker: DockerCLI | None = None) -> list[Check]:
    docker = docker or DockerCLI()
    checks: list[Check] = []
    arch = normalise_arch(platform.machine())
    system = f"{platform.system()} {platform.release()}"
    checks.append(Check("system", "info", t("doctor.system", system=system, arch=arch)))

    info = None
    if not docker.executable:
        checks.append(
            Check("docker", "fail", t("doctor.docker_missing"), t("doctor.docker_missing_hint"))
        )
    else:
        info = docker.info()
        if info is None:
            checks.append(
                Check("docker", "fail", t("doctor.daemon_down"), t("doctor.daemon_down_hint"))
            )
        else:
            checks.append(
                Check(
                    "docker",
                    "ok",
                    t(
                        "doctor.docker_ok",
                        version=info.get("ServerVersion"),
                        arch=normalise_arch(str(info.get("Architecture", ""))),
                    ),
                )
            )
        compose = docker.compose_version()
        if compose is None:
            checks.append(
                Check("compose", "fail", t("doctor.compose_missing"), t("doctor.compose_hint"))
            )
        elif _version_tuple(compose) < MIN_COMPOSE:
            checks.append(
                Check(
                    "compose",
                    "warn",
                    t("doctor.compose_old", version=compose),
                    t("doctor.compose_hint"),
                )
            )
        else:
            checks.append(Check("compose", "ok", t("doctor.compose_ok", version=compose)))

    if sys.platform == "win32" and info is not None:
        kernel = str(info.get("KernelVersion", ""))
        if "wsl2" in kernel.lower():
            checks.append(Check("wsl", "ok", t("doctor.wsl_ok")))
        else:
            checks.append(Check("wsl", "warn", t("doctor.wsl_missing"), t("doctor.wsl_hint")))

    compose_data = _compose_data(root)
    docker_arch = normalise_arch(str(info.get("Architecture", ""))) if info else arch
    if docker_arch == "arm64":
        for name, service in (compose_data.get("services") or {}).items():
            image = str((service or {}).get("image", ""))
            if image and amd64_only(image) and not (service or {}).get("platform"):
                checks.append(
                    Check(
                        "platform",
                        "warn",
                        t("doctor.amd64_only", service=name, image=image),
                        t("doctor.amd64_only_hint"),
                    )
                )

    ports = _published_ports(compose_data) or list(COMMON_PORTS)
    busy = [port for port in ports if port_in_use(port)]
    if busy:
        checks.append(
            Check(
                "ports",
                "warn",
                t("doctor.ports_busy", ports=", ".join(map(str, busy))),
                t("doctor.ports_hint"),
            )
        )
    else:
        checks.append(
            Check("ports", "ok", t("doctor.ports_free", ports=", ".join(map(str, ports))))
        )

    try:
        free = shutil.disk_usage(root).free / 1024**3
    except OSError:
        free = None
    if free is not None:
        if free < LOW_DISK_GB:
            checks.append(
                Check("disk", "warn", t("doctor.disk_low", free=f"{free:.1f}"), t("doctor.disk_hint"))
            )
        else:
            checks.append(Check("disk", "ok", t("doctor.disk_ok", free=f"{free:.1f}")))
    return checks
