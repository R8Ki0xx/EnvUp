"""Python: Django, Flask, FastAPI and plain scripts."""

from __future__ import annotations

import re
import sys
from typing import Any

from envup.models import Detected, Finding, ServiceProfile, ServiceSpec
from envup.scanner.base import DirContext, Detector
from envup.scanner.versions import pick_version

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on Python 3.10 only
    import tomli as tomllib

PYTHON_VERSIONS = ["3.12", "3.11", "3.13", "3.10", "3.14", "3.9", "3.8"]
DEFAULT_PORTS = {"django": 8000, "fastapi": 8000, "flask": 5000}
MANIFESTS = ("requirements.txt", "pyproject.toml", "Pipfile", "uv.lock", "poetry.lock")
SCRIPT_NAMES = ("main.py", "app.py", "run.py", "bot.py", "server.py")

ENV_PATTERNS = (
    r"\bgetenv\(\s*['\"]([A-Za-z_]\w*)['\"]",
    r"\benviron\[\s*['\"]([A-Za-z_]\w*)['\"]\s*\]",
    r"\benviron\.get\(\s*['\"]([A-Za-z_]\w*)['\"]",
    r"\benviron\.setdefault\(\s*['\"](?!DJANGO_SETTINGS_MODULE)([A-Za-z_]\w*)['\"]",
)
ENVIRON_PATTERNS = (r"\benv(?:\.\w+)?\(\s*['\"]([A-Z_][A-Z0-9_]*)['\"]",)
DECOUPLE_PATTERNS = (r"\bconfig\(\s*['\"]([A-Z_][A-Z0-9_]*)['\"]",)


def normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


_REQUIREMENT = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._\-]*)\s*(\[[^\]]*\])?\s*([^;#]*)")


class PythonDetector(Detector):
    language = "python"
    template = "python"
    service_packages = {
        "mysqlclient": "mysql",
        "pymysql": "mysql",
        "aiomysql": "mysql",
        "asyncmy": "mysql",
        "mysql-connector-python": "mysql",
        "psycopg": "postgresql",
        "psycopg2": "postgresql",
        "psycopg2-binary": "postgresql",
        "asyncpg": "postgresql",
        "pg8000": "postgresql",
        "redis": "redis",
        "django-redis": "redis",
        "aioredis": "redis",
        "pymongo": "mongodb",
        "motor": "mongodb",
        "mongoengine": "mongodb",
        "beanie": "mongodb",
    }

    def matches(self, ctx: DirContext) -> bool:
        return any(ctx.has(name) for name in (*MANIFESTS, "manage.py"))

    def loose_matches(self, ctx: DirContext) -> bool:
        return any(
            p.endswith(".py") and "/" not in p.removeprefix(ctx.directory + "/")
            for p in ctx.all_files()
        )

    # --- dependency parsing -------------------------------------------------

    def _toml(self, ctx: DirContext, name: str) -> dict[str, Any]:
        try:
            return tomllib.loads(ctx.read(name) or "")
        except tomllib.TOMLDecodeError:
            return {}

    def _requirements(
        self, ctx: DirContext, path: str, seen: set[str]
    ) -> list[tuple[str, str, str]]:
        """``(name, specification, evidence)`` entries of a requirements file."""
        if path in seen or len(seen) > 20:
            return []
        seen.add(path)
        text = ctx.files.read(path)
        if text is None:
            return []
        result = []
        for number, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            include = re.match(r"^(?:-r|--requirement)\s*=?\s*(\S+)", stripped)
            if include:
                folder = path.rsplit("/", 1)[0] + "/" if "/" in path else ""
                nested = (folder + include.group(1).replace("\\", "/")).replace("/./", "/")
                result += self._requirements(ctx, nested.removeprefix("./"), seen)
                continue
            if not stripped or stripped.startswith(("#", "-")) or "://" in stripped:
                continue
            match = _REQUIREMENT.match(stripped)
            if match:
                spec = "".join(part or "" for part in match.groups()).strip()
                result.append((normalise(match.group(1)), spec, f"{path}:{number}"))
        return result

    def _declared(self, ctx: DirContext) -> list[tuple[str, str, str]]:
        found: list[tuple[str, str, str]] = []
        if ctx.has("requirements.txt"):
            found += self._requirements(ctx, ctx.path("requirements.txt"), set())

        def line_evidence(file: str, name: str) -> str:
            pattern = re.escape(name).replace(r"\-", "[-_.]")
            return ctx.files.evidence(ctx.path(file), rf"(?i)(?<![\w-]){pattern}(?![\w-])")

        if ctx.has("pyproject.toml"):
            data = self._toml(ctx, "pyproject.toml")
            project = data.get("project", {})
            listed = list(project.get("dependencies", []))
            for group in project.get("optional-dependencies", {}).values():
                listed += group
            for group in data.get("dependency-groups", {}).values():
                listed += [item for item in group if isinstance(item, str)]
            for item in listed:
                match = _REQUIREMENT.match(str(item))
                if match:
                    name = normalise(match.group(1))
                    found.append((name, str(item), line_evidence("pyproject.toml", match.group(1))))
            poetry = data.get("tool", {}).get("poetry", {})
            sections = [poetry.get("dependencies", {}), poetry.get("dev-dependencies", {})]
            sections += [g.get("dependencies", {}) for g in poetry.get("group", {}).values()]
            for section in sections:
                for name, value in section.items():
                    if name.lower() == "python":
                        continue
                    extras = value.get("extras", []) if isinstance(value, dict) else []
                    suffix = f"[{','.join(extras)}]" if extras else ""
                    found.append(
                        (normalise(name), name + suffix, line_evidence("pyproject.toml", name))
                    )
        if ctx.has("Pipfile"):
            data = self._toml(ctx, "Pipfile")
            for section in ("packages", "dev-packages"):
                for name, value in data.get(section, {}).items():
                    extras = value.get("extras", []) if isinstance(value, dict) else []
                    suffix = f"[{','.join(extras)}]" if extras else ""
                    found.append((normalise(name), name + suffix, line_evidence("Pipfile", name)))
        return found

    def dependency_sources(self, ctx: DirContext) -> list[tuple[str, str]]:
        return [(name, evidence) for name, _, evidence in self._declared(ctx)]

    # --- detection ------------------------------------------------------------

    def detect(self, ctx: DirContext) -> ServiceProfile:
        declared = self._declared(ctx)
        names: dict[str, str] = {}
        for name, _, evidence in declared:
            names.setdefault(name, evidence)
        sources = ctx.sources(".py")
        manifest = next((ctx.path(m) for m in MANIFESTS if ctx.has(m)), None)

        findings: dict[str, Finding] = {
            "language": Finding(
                confidence=0.95 if manifest else 0.7,
                evidence=manifest or (sources[0] if sources else ""),
            )
        }
        framework, findings["framework"] = self._framework(ctx, names, sources)
        pm, findings["package_manager"] = self._package_manager(ctx)
        runtime = self._runtime(ctx)
        start, port_hit, findings["start_command"] = self._start(ctx, framework, sources)
        ports, findings["ports"] = self._ports(ctx, framework, sources, port_hit)
        if start and ports:
            start = self._apply_port(start, ports[0])

        patterns = list(ENV_PATTERNS)
        if "django-environ" in names or "environs" in names:
            patterns += ENVIRON_PATTERNS
        if "python-decouple" in names:
            patterns += DECOUPLE_PATTERNS
        env_vars, findings["env_vars"] = ctx.collect_env_vars(sources, patterns)
        env_vars = [name for name in env_vars if name != "PORT"]

        return ServiceProfile(
            name="app",
            path=ctx.directory,
            language=self.language,
            runtime_version=runtime,
            framework=framework,
            package_manager=pm,
            start_command=start,
            ports=ports,
            env_vars=env_vars,
            packages=list(dict.fromkeys(spec for _, spec, _ in declared)),
            findings=findings,
        )

    def _framework(
        self, ctx: DirContext, names: dict[str, str], sources: list[str]
    ) -> tuple[str, Finding]:
        manage = self._manage_py(ctx)
        if manage and ("django" in names or self._imports(ctx, [manage], "django")):
            return "django", Finding(confidence=0.97, evidence=names.get("django", manage))
        for package in ("django", "fastapi", "flask"):
            if package in names:
                return package, Finding(confidence=0.9, evidence=names[package])
        for package in ("fastapi", "flask"):
            hit = self._imports(ctx, sources, package)
            if hit:
                return package, Finding(confidence=0.65, evidence=hit)
        return "script", Finding(confidence=0.7, evidence=sources[0] if sources else "")

    @staticmethod
    def _imports(ctx: DirContext, paths: list[str], module: str) -> str:
        hit = next(ctx.search(paths, rf"^\s*(?:from|import)\s+{module}\b"), None)
        return f"{hit[0]}:{hit[1]}" if hit else ""

    def _manage_py(self, ctx: DirContext) -> str | None:
        found = [p for p in ctx.all_files() if p == ctx.path("manage.py")]
        found += [p for p in ctx.all_files() if p.endswith("/manage.py")]
        return found[0] if found else None

    def _package_manager(self, ctx: DirContext) -> tuple[str, Finding]:
        def finding(confidence: float, name: str) -> Finding:
            return Finding(confidence=confidence, evidence=ctx.path(name))

        if ctx.has("uv.lock"):
            return "uv", finding(0.95, "uv.lock")
        if ctx.has("poetry.lock"):
            return "poetry", finding(0.95, "poetry.lock")
        if ctx.has("Pipfile"):
            return "pipenv", finding(0.9, "Pipfile")
        if ctx.has("requirements.txt"):
            return "pip", finding(0.9, "requirements.txt")
        if ctx.has("pyproject.toml"):
            data = self._toml(ctx, "pyproject.toml")
            if "poetry" in data.get("tool", {}):
                return "poetry", finding(0.85, "pyproject.toml")
            return "pip", finding(0.8, "pyproject.toml")
        return "pip", Finding(confidence=0.6, evidence="")

    def _runtime(self, ctx: DirContext) -> Detected[str]:
        def detected(constraint: str, confidence: float, evidence: str) -> Detected[str] | None:
            version = pick_version(constraint, PYTHON_VERSIONS)
            if not version or "." not in version:
                return None
            return Detected(value=version, confidence=confidence, evidence=evidence)

        found = ctx.find_up(".python-version")
        if found:
            lines = (ctx.files.read(found) or "").strip().splitlines()
            match = re.search(r"(\d+\.\d+)", lines[0]) if lines else None
            if match:
                return Detected(value=match.group(1), confidence=0.95, evidence=f"{found}:1")
        runtime = ctx.read("runtime.txt")
        if runtime:
            match = re.search(r"python-(\d+\.\d+)", runtime)
            if match:
                return Detected(
                    value=match.group(1), confidence=0.85, evidence=f"{ctx.path('runtime.txt')}:1"
                )
        if ctx.has("Pipfile"):
            required = self._toml(ctx, "Pipfile").get("requires", {})
            raw = required.get("python_version") or required.get("python_full_version")
            if raw:
                match = re.match(r"(\d+\.\d+)", str(raw))
                if match:
                    evidence = ctx.files.evidence(ctx.path("Pipfile"), r"python_(full_)?version")
                    return Detected(value=match.group(1), confidence=0.9, evidence=evidence)
        if ctx.has("pyproject.toml"):
            data = self._toml(ctx, "pyproject.toml")
            path = ctx.path("pyproject.toml")
            constraint = data.get("project", {}).get("requires-python")
            if constraint:
                result = detected(
                    str(constraint), 0.85, ctx.files.evidence(path, r"requires-python")
                )
                if result:
                    return result
            poetry = data.get("tool", {}).get("poetry", {}).get("dependencies", {}).get("python")
            if isinstance(poetry, str):
                result = detected(poetry, 0.8, ctx.files.evidence(path, r"^python\s*="))
                if result:
                    return result
        return Detected(value=PYTHON_VERSIONS[0], confidence=0.4, evidence="")

    @staticmethod
    def _module(ctx: DirContext, path: str) -> tuple[str, str]:
        """``(module, app_dir)`` for a source file relative to the service folder."""
        relative = path if ctx.directory == "." else path.removeprefix(ctx.directory + "/")
        app_dir = ""
        if relative.startswith("src/") and not ctx.has("src/__init__.py"):
            relative, app_dir = relative.removeprefix("src/"), "src"
        module = relative.removesuffix(".py").removesuffix("/__init__")
        return module.replace("/", "."), app_dir

    @staticmethod
    def _preferred(paths: list[str]) -> list[str]:
        order = {"main.py": 0, "app.py": 1, "server.py": 2, "run.py": 3, "__init__.py": 4}
        return sorted(
            paths, key=lambda p: (p.count("/"), order.get(p.rsplit("/", 1)[-1], 9), p)
        )

    def _start(
        self, ctx: DirContext, framework: str, sources: list[str]
    ) -> tuple[str | None, tuple[int, str] | None, Finding]:
        ordered = self._preferred(sources)
        if framework == "django":
            manage = self._manage_py(ctx)
            if manage:
                relative = manage if ctx.directory == "." else manage.removeprefix(ctx.directory + "/")
                return (
                    f"python {relative} runserver 0.0.0.0:8000",
                    ctx.first_port(ordered, [r"runserver\s+[\d.]*:(\d{2,5})"]),
                    Finding(confidence=0.95, evidence=manage),
                )
            return None, None, Finding(confidence=0.2, evidence="")

        if framework in ("fastapi", "flask"):
            cls = "FastAPI" if framework == "fastapi" else "Flask"
            factory = None
            instance = next(
                ctx.search(ordered, rf"^([A-Za-z_]\w*)\s*(?::\s*[\w.]+\s*)?=\s*(?:\w+\.)?{cls}\("),
                None,
            )
            if instance is None:
                factory = next(
                    ctx.search(ordered, r"^def\s+(create_app|make_app|app_factory)\s*\("), None
                )
            hit = instance or factory
            if hit:
                path, line, match = hit
                module, app_dir = self._module(ctx, path)
                target = f"{module}:{match.group(1)}"
                if framework == "fastapi":
                    command = f"uvicorn {target} --host 0.0.0.0 --port 8000"
                    if factory:
                        command += " --factory"
                    if app_dir:
                        command += f" --app-dir {app_dir}"
                else:
                    command = f"flask --app {target} run --host 0.0.0.0 --port 5000"
                    if app_dir:
                        command = f"env PYTHONPATH={app_dir} {command}"
                port = ctx.first_port(
                    [path],
                    [
                        r"\.run\([^)]*\bport\s*=\s*(\d{2,5})",
                        r"(?:getenv|environ\.get)\(\s*['\"]PORT['\"]\s*,\s*['\"]?(\d{2,5})",
                    ],
                )
                return command, port, Finding(confidence=0.9, evidence=f"{path}:{line}")
            guess = (
                "uvicorn main:app --host 0.0.0.0 --port 8000"
                if framework == "fastapi"
                else "flask --app app run --host 0.0.0.0 --port 5000"
            )
            return guess, None, Finding(confidence=0.4, evidence="")

        return self._script_start(ctx, ordered)

    def _script_start(
        self, ctx: DirContext, ordered: list[str]
    ) -> tuple[str | None, tuple[int, str] | None, Finding]:
        def relative(path: str) -> str:
            return path if ctx.directory == "." else path.removeprefix(ctx.directory + "/")

        guarded = [
            path
            for path in ordered
            if next(ctx.search([path], r"^if\s+__name__\s*==\s*['\"]__main__['\"]"), None)
        ]
        chosen, confidence = None, 0.0
        for name in SCRIPT_NAMES:
            if ctx.path(name) in ordered:
                chosen, confidence = ctx.path(name), 0.85 if ctx.path(name) in guarded else 0.75
                break
        if chosen is None and len(guarded) == 1:
            chosen, confidence = guarded[0], 0.75
        if chosen is None and len(ordered) == 1:
            chosen, confidence = ordered[0], 0.7
        if chosen is None and ordered:
            chosen, confidence = (guarded or ordered)[0], 0.4
        if chosen is None:
            return None, None, Finding(confidence=0.2, evidence="")
        port = ctx.first_port(
            ordered,
            [
                r"(?:HTTPServer|TCPServer|ThreadingHTTPServer)\(\s*\([^,]*,\s*(\d{2,5})",
                r"\.run\([^)]*\bport\s*=\s*(\d{2,5})",
                r"\bPORT['\"]\s*,\s*['\"]?(\d{2,5})",
            ],
        )
        return f"python {relative(chosen)}", port, Finding(confidence=confidence, evidence=chosen)

    def _ports(
        self,
        ctx: DirContext,
        framework: str,
        sources: list[str],
        hit: tuple[int, str] | None,
    ) -> tuple[list[int], Finding]:
        if hit:
            return [hit[0]], Finding(confidence=0.85, evidence=hit[1])
        example = ctx.first_port(ctx.env_example_files(), [r"^\s*PORT\s*=\s*['\"]?(\d{2,5})"])
        if example:
            return [example[0]], Finding(confidence=0.8, evidence=example[1])
        if framework in DEFAULT_PORTS:
            return [DEFAULT_PORTS[framework]], Finding(confidence=0.7, evidence="")
        server = next(
            ctx.search(sources, r"\b(HTTPServer|serve_forever|run_app|web\.Application)\b"), None
        )
        if server:
            return [8000], Finding(confidence=0.4, evidence=f"{server[0]}:{server[1]}")
        return [], Finding(confidence=0.7, evidence="")

    @staticmethod
    def _apply_port(command: str, port: int) -> str:
        command = re.sub(r"(--port )\d+", rf"\g<1>{port}", command)
        return re.sub(r"(0\.0\.0\.0:)\d+", rf"\g<1>{port}", command)

    # --- generation -----------------------------------------------------------

    def facts(self, ctx: DirContext, spec: ServiceSpec) -> dict[str, Any]:
        declared = self._declared(ctx)
        names = {name for name, _, _ in declared}
        extras = {normalise(s.split("[")[0]): s for _, s, _ in declared if "[" in s}
        pm = spec.package_manager or "pip"

        build_packages: list[str] = []
        runtime_packages: list[str] = []
        if "mysqlclient" in names:
            build_packages += ["build-essential", "pkg-config", "default-libmysqlclient-dev"]
            runtime_packages += ["libmariadb3"]
        if "psycopg2" in names:
            build_packages += ["build-essential", "libpq-dev"]
            runtime_packages += ["libpq5"]
        if "psycopg" in names and "binary" not in extras.get("psycopg", ""):
            runtime_packages += ["libpq5"]

        command = (spec.start or "").split()
        extra_packages = []
        for server in ("uvicorn", "gunicorn", "flask"):
            if server in command[:3] and server not in names:
                # FastAPI's [standard] extra already brings uvicorn along.
                if server == "uvicorn" and "standard" in extras.get("fastapi", ""):
                    continue
                if server == "flask" and spec.framework == "flask" and names:
                    continue
                extra_packages.append(server)

        has_project = False
        if ctx.has("pyproject.toml"):
            has_project = bool(self._toml(ctx, "pyproject.toml").get("project", {}).get("dependencies"))
        if ctx.has("requirements.txt"):
            requirement_files = sorted(
                {evidence.rsplit(":", 1)[0] for _, _, evidence in
                 self._requirements(ctx, ctx.path("requirements.txt"), set())}
                | {ctx.path("requirements.txt")}
            )
        else:
            requirement_files = []
        prefix = "" if ctx.directory == "." else ctx.directory + "/"
        return {
            "pm": pm,
            "requirement_files": [p.removeprefix(prefix) for p in requirement_files if p.startswith(prefix)],
            "has_pyproject": ctx.has("pyproject.toml"),
            "has_project_dependencies": has_project,
            "has_uv_lock": ctx.has("uv.lock"),
            "has_poetry_lock": ctx.has("poetry.lock"),
            "has_pipfile": ctx.has("Pipfile"),
            "has_pipfile_lock": ctx.has("Pipfile.lock"),
            "build_packages": sorted(set(build_packages)),
            "runtime_packages": sorted(set(runtime_packages)),
            "needs_source": self._needs_source(ctx, requirement_files),
            "extra_pip_packages": extra_packages,
        }

    @staticmethod
    def _needs_source(ctx: DirContext, requirement_files: list[str]) -> bool:
        """``-e .`` style entries can only be installed once the sources are there."""
        local = re.compile(r"^\s*(?:-e\b|\.{1,2}(?:/|\[|\s*$))", re.MULTILINE)
        return any(local.search(ctx.files.read(path) or "") for path in requirement_files)

    def devcontainer_extensions(self, spec: ServiceSpec) -> list[str]:
        extensions = ["ms-python.python", "ms-python.vscode-pylance"]
        if spec.framework == "django":
            extensions.append("batisteo.vscode-django")
        return extensions
