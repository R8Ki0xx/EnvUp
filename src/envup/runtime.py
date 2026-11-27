"""``envup up`` and ``envup down``: the teammate's side."""

from __future__ import annotations

import subprocess
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from envup.console import Output
from envup.errors import EnvUpError
from envup.i18n import t
from envup.verifier.docker import DockerCLI
from envup.verifier.health import published_ports
from envup.verifier.session import VERIFY_SUFFIX
from envup.workspace import env_is_ignored

STOP_TIMEOUT = 300


def _compose(root: Path) -> tuple[Path, dict]:
    path = root / "compose.yaml"
    if not path.is_file():
        raise EnvUpError("no_compose")
    try:
        data = YAML(typ="safe").load(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, YAMLError) as error:
        raise EnvUpError("compose_invalid", detail=str(error).splitlines()[0]) from error
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
        raise EnvUpError("compose_invalid", detail="services")
    return path, data


def urls_of(compose: dict) -> dict[str, str]:
    result = {}
    for name, service in compose["services"].items():
        ports = published_ports(service or {})
        if ports:
            result[name] = f"http://localhost:{ports[0]}"
    return result


def env_hints(root: Path, out: Output) -> None:
    if (root / ".env.example").is_file() and not (root / ".env").exists():
        out.warn(t("up.copy_env"))
    if (root / ".env").exists() and not env_is_ignored(root):
        out.warn(t("generate.env_not_ignored"))


def up(
    root: Path,
    out: Output,
    *,
    build: bool = False,
    detach: bool = False,
    docker: DockerCLI | None = None,
) -> dict:
    docker = docker or DockerCLI()
    path, compose = _compose(root)
    docker.require()
    env_hints(root, out)
    # With JSON output stdout belongs to the result, so run in the background.
    detach = detach or out.json_mode
    args = ["up", *(["--build"] if build else []), *(["-d"] if detach else [])]
    command = docker.compose_args([path], None, *args)
    if out.json_mode:
        result = docker.stream(command, cwd=root, timeout=3600, on_line=out.stream)
        code = result.returncode
    else:
        # Hand the terminal to compose so logs, colours and Ctrl+C behave as usual.
        code = _passthrough([str(docker.executable), *command], root)
    if code not in (0, 130):
        raise EnvUpError("up_failed", code=code)
    urls = urls_of(compose)
    if detach:
        out.success(t("up.started"))
        for name, url in urls.items():
            out.info(f"    {name}: {url}")
    return {"ok": True, "detached": detach, "urls": urls}


def _passthrough(command: list[str], root: Path) -> int:
    process = subprocess.Popen(command, cwd=root)
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:
            # Compose received the same Ctrl+C and is stopping the containers.
            try:
                process.wait(timeout=60)
            except (KeyboardInterrupt, subprocess.TimeoutExpired):
                process.kill()
            return 130


def down(
    root: Path, out: Output, *, volumes: bool = False, docker: DockerCLI | None = None
) -> dict:
    docker = docker or DockerCLI()
    path, compose = _compose(root)
    docker.require()
    flags = ["down", "--remove-orphans", *(["--volumes"] if volumes else [])]
    result = docker.stream(
        docker.compose_args([path], None, *flags),
        cwd=root,
        timeout=STOP_TIMEOUT,
        on_line=out.stream,
    )
    if not result.ok:
        raise EnvUpError("down_failed", code=result.returncode)
    # Containers left behind by ``envup verify --keep``; their data is throwaway.
    verify_project = f"{compose.get('name') or 'envup'}{VERIFY_SUFFIX}"
    leftovers = docker.capture(
        ["ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={verify_project}"]
    )
    cleaned = bool(leftovers.ok and leftovers.output.strip())
    if cleaned:
        docker.stream(
            docker.compose_args([path], verify_project, "down", "--remove-orphans", "--volumes"),
            cwd=root,
            timeout=STOP_TIMEOUT,
            on_line=out.stream,
        )
    out.success(t("down.done_volumes" if volumes else "down.done"))
    return {"ok": True, "volumes_removed": volumes, "verify_cleaned": cleaned}
