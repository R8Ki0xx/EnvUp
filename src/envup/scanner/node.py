"""Node.js: Vite, Next.js, Express, NestJS and plain scripts."""

from __future__ import annotations

import json
import re
from typing import Any

from envup.models import Detected, Finding, ServiceProfile, ServiceSpec
from envup.scanner.base import DirContext, Detector
from envup.scanner.versions import pick_version

# Preference order: the first version satisfying the constraint wins.
NODE_VERSIONS = ["22", "24", "20", "18", "26", "16"]
LTS_NAMES = {"hydrogen": "18", "iron": "20", "jod": "22", "krypton": "24"}
LOCKFILES = (
    ("pnpm-lock.yaml", "pnpm"),
    ("yarn.lock", "yarn"),
    ("package-lock.json", "npm"),
    ("npm-shrinkwrap.json", "npm"),
)
DEFAULT_PORTS = {"vite": 5173, "nextjs": 3000, "express": 3000, "nestjs": 3000}
SOURCE_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".mts", ".jsx", ".tsx", ".vue", ".svelte")
OTHER_SERVERS = ("koa", "fastify", "@hapi/hapi", "hono", "restify", "polka")
DEV_SERVER_HINTS = ("nodemon", "ts-node-dev", "--watch", "react-scripts start", "tsx watch")

ENV_PATTERNS = (
    r"process\.env\.([A-Z_][A-Z0-9_]*)",
    r"process\.env\[\s*['\"]([A-Za-z_]\w*)['\"]\s*\]",
    r"import\.meta\.env\.(VITE_[A-Z0-9_]+)",
)
PORT_PATTERNS = (
    r"process\.env\.PORT\s*(?:\|\||\?\?)\s*['\"]?(\d{2,5})",
    r"\.listen\(\s*(\d{2,5})\b",
    r"\.listen\(\s*\{[^}]*\bport:\s*(\d{2,5})",
    r"\b(?:PORT|port)['\"]?\)?\s*(?:\|\||\?\?)\s*['\"]?(\d{2,5})",
    r"\bPORT\s*=\s*(?:Number\()?(\d{2,5})\b",
)


def run_script(pm: str, name: str, extra: str = "") -> str:
    """The command line that runs a package.json script."""
    if pm == "npm":
        base = "npm start" if name == "start" else f"npm run {name}"
        return f"{base} -- {extra}" if extra else base
    base = f"{pm} {name}"
    return f"{base} {extra}" if extra else base


class NodeDetector(Detector):
    language = "node"
    template = "node.Dockerfile.j2"
    service_packages = {
        "mysql": "mysql",
        "mysql2": "mysql",
        "mariadb": "mysql",
        "pg": "postgresql",
        "postgres": "postgresql",
        "pg-promise": "postgresql",
        "redis": "redis",
        "ioredis": "redis",
        "bullmq": "redis",
        "bull": "redis",
        "mongodb": "mongodb",
        "mongoose": "mongodb",
    }

    def matches(self, ctx: DirContext) -> bool:
        return ctx.has("package.json")

    def _package_json(self, ctx: DirContext) -> dict[str, Any] | None:
        try:
            data = json.loads(ctx.read("package.json") or "")
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _dependencies(data: dict[str, Any]) -> dict[str, str]:
        merged: dict[str, str] = {}
        for key in ("dependencies", "devDependencies"):
            section = data.get(key)
            if isinstance(section, dict):
                merged.update({str(k): str(v) for k, v in section.items()})
        return merged

    def dependency_sources(self, ctx: DirContext) -> list[tuple[str, str]]:
        data = self._package_json(ctx) or {}
        path = ctx.path("package.json")
        return [
            (name, ctx.files.evidence(path, rf'"{re.escape(name)}"\s*:'))
            for name in self._dependencies(data)
        ]

    def detect(self, ctx: DirContext) -> ServiceProfile:
        data = self._package_json(ctx)
        path = ctx.path("package.json")
        findings: dict[str, Finding] = {}
        findings["language"] = Finding(confidence=1.0 if data is not None else 0.3, evidence=path)
        data = data or {}
        deps = self._dependencies(data)
        scripts = {
            str(k): str(v)
            for k, v in (data.get("scripts") or {}).items()
            if isinstance(v, str)
        }

        def dep_line(name: str) -> str:
            return ctx.files.evidence(path, rf'"{re.escape(name)}"\s*:')

        framework, evidence = self._framework(deps, scripts)
        findings["framework"] = Finding(
            confidence=0.95 if evidence else 0.7, evidence=dep_line(evidence) if evidence else path
        )
        pm, findings["package_manager"] = self._package_manager(ctx, data)
        runtime = self._runtime(ctx, data)
        start, build, stage, findings["start_command"] = self._commands(
            ctx, data, framework, scripts, pm, deps
        )
        ports, findings["ports"] = self._ports(ctx, framework, scripts, deps, start)
        sources = ctx.sources(*SOURCE_SUFFIXES)
        env_vars, findings["env_vars"] = ctx.collect_env_vars(sources, ENV_PATTERNS)
        for name, line, match in ctx.search(sources, r"\{([^{}]+)\}\s*=\s*process\.env\b"):
            for item in match.group(1).split(","):
                variable = item.split(":")[0].split("=")[0].strip()
                if re.fullmatch(r"[A-Z_][A-Z0-9_]*", variable) and variable != "NODE_ENV":
                    env_vars = sorted({*env_vars, variable})
        env_vars = [name for name in env_vars if name != "PORT"]

        return ServiceProfile(
            name="app",
            path=ctx.directory,
            language=self.language,
            runtime_version=runtime,
            framework=framework,
            package_manager=pm,
            build_command=build,
            start_command=start,
            stage=stage,
            ports=ports,
            env_vars=env_vars,
            packages=[f"{name}@{version}" for name, version in deps.items()],
            findings=findings,
        )

    @staticmethod
    def _framework(deps: dict[str, str], scripts: dict[str, str]) -> tuple[str, str]:
        if "@nestjs/core" in deps:
            return "nestjs", "@nestjs/core"
        if "next" in deps:
            return "nextjs", "next"
        start = scripts.get("start", "")
        if "express" in deps and ("vite" not in deps or re.search(r"\b(node|tsx|ts-node)\b", start)):
            return "express", "express"
        if "vite" in deps:
            return "vite", "vite"
        return "generic", ""

    def _package_manager(self, ctx: DirContext, data: dict[str, Any]) -> tuple[str, Finding]:
        declared = str(data.get("packageManager", ""))
        match = re.match(r"(npm|pnpm|yarn)@", declared)
        if match:
            evidence = ctx.files.evidence(ctx.path("package.json"), r'"packageManager"')
            return match.group(1), Finding(confidence=0.95, evidence=evidence)
        for lockfile, pm in LOCKFILES:
            if ctx.has(lockfile):
                return pm, Finding(confidence=0.95, evidence=ctx.path(lockfile))
        return "npm", Finding(confidence=0.6, evidence=ctx.path("package.json"))

    def _runtime(self, ctx: DirContext, data: dict[str, Any]) -> Detected[str]:
        for name in (".nvmrc", ".node-version"):
            found = ctx.find_up(name)
            if not found:
                continue
            text = (ctx.files.read(found) or "").strip().splitlines()
            raw = text[0].strip().lower() if text else ""
            if raw.startswith("lts/"):
                version = LTS_NAMES.get(raw[4:], NODE_VERSIONS[0])
            else:
                version = pick_version(raw, NODE_VERSIONS)
            if version:
                return Detected(value=version, confidence=0.95, evidence=f"{found}:1")
        engines = data.get("engines")
        if isinstance(engines, dict) and engines.get("node"):
            version = pick_version(str(engines["node"]), NODE_VERSIONS)
            if version:
                evidence = ctx.files.evidence(ctx.path("package.json"), r'"node"\s*:')
                return Detected(value=version, confidence=0.85, evidence=evidence)
        return Detected(value=NODE_VERSIONS[0], confidence=0.4, evidence="")

    def _commands(
        self,
        ctx: DirContext,
        data: dict[str, Any],
        framework: str,
        scripts: dict[str, str],
        pm: str,
        deps: dict[str, str],
    ) -> tuple[str | None, str | None, str, Finding]:
        path = ctx.path("package.json")

        def found(name: str, confidence: float = 0.95) -> Finding:
            evidence = ctx.files.evidence(path, rf'"{re.escape(name)}"\s*:\s*"')
            return Finding(confidence=confidence, evidence=evidence)

        build = run_script(pm, "build") if "build" in scripts else None

        if framework == "vite":
            for name in ("dev", "start", "serve"):
                if name in scripts and "preview" not in scripts[name]:
                    extra = "" if "--host" in scripts[name] else "--host 0.0.0.0"
                    return run_script(pm, name, extra), None, "dev", found(name)
            if "preview" in scripts:
                command = run_script(pm, "preview", "--host 0.0.0.0")
                return command, build, "runtime", found("preview", 0.8)
            return "npx vite --host 0.0.0.0", None, "dev", Finding(confidence=0.6, evidence=path)

        if framework == "nextjs":
            if "start" in scripts and build:
                return run_script(pm, "start"), build, "runtime", found("start")
            if "dev" in scripts:
                return run_script(pm, "dev"), None, "dev", found("dev", 0.85)
            return "npx next dev", None, "dev", Finding(confidence=0.5, evidence=path)

        if framework == "nestjs":
            if "start:prod" in scripts and build:
                return run_script(pm, "start:prod"), build, "runtime", found("start:prod")
            if build:
                return "node dist/main.js", build, "runtime", found("build", 0.75)
            if "start:dev" in scripts:
                return run_script(pm, "start:dev"), None, "dev", found("start:dev", 0.85)

        if "start" in scripts:
            script = scripts["start"]
            if any(hint in script for hint in DEV_SERVER_HINTS):
                return run_script(pm, "start"), None, "dev", found("start", 0.85)
            compiled = "typescript" in deps or re.search(r"\b(dist|build|lib)/", script)
            return run_script(pm, "start"), build if compiled else None, "runtime", found("start")

        main = data.get("main")
        candidates = [main] if isinstance(main, str) else []
        candidates += ["server.js", "app.js", "index.js", "src/server.js", "src/index.js"]
        for index, candidate in enumerate(candidates):
            name = str(candidate).removeprefix("./")
            if re.fullmatch(r"[\w./\-]+", name) and ctx.has(name):
                confidence = 0.8 if index == 0 and isinstance(main, str) else 0.7
                if "dev" in scripts:
                    confidence = 0.65
                return (
                    f"node {name}",
                    None,
                    "runtime",
                    Finding(confidence=confidence, evidence=ctx.path(name)),
                )
        if "dev" in scripts:
            return run_script(pm, "dev"), None, "dev", found("dev", 0.7)
        return None, None, "runtime", Finding(confidence=0.2, evidence=path)

    def _ports(
        self,
        ctx: DirContext,
        framework: str,
        scripts: dict[str, str],
        deps: dict[str, str],
        start: str | None,
    ) -> tuple[list[int], Finding]:
        path = ctx.path("package.json")
        script_name = ""
        if start:
            words = [w for w in start.split() if w not in ("npm", "pnpm", "yarn", "run")]
            script_name = words[0] if words else ""
        script = scripts.get(script_name, "")
        match = re.search(r"(?:--port|(?<![\w-])-p)[ =](\d{2,5})\b", script)
        if match:
            evidence = ctx.files.evidence(path, rf'"{re.escape(script_name)}"\s*:\s*"')
            return [int(match.group(1))], Finding(confidence=0.9, evidence=evidence)

        if framework == "vite":
            configs = [p for p in ctx.all_files() if re.search(r"(^|/)vite\.config\.\w+$", p)]
            hit = ctx.first_port(configs, [r"^\s*port:\s*(\d{2,5})", r"\bport:\s*(\d{2,5})"])
            if hit:
                return [hit[0]], Finding(confidence=0.9, evidence=hit[1])
        elif framework != "nextjs":
            sources = ctx.sources(*SOURCE_SUFFIXES)
            hit = ctx.first_port(sources, PORT_PATTERNS)
            if hit:
                return [hit[0]], Finding(confidence=0.9, evidence=hit[1])

        hit = ctx.first_port(ctx.env_example_files(), [r"^\s*PORT\s*=\s*['\"]?(\d{2,5})"])
        if hit:
            return [hit[0]], Finding(confidence=0.8, evidence=hit[1])
        if framework in DEFAULT_PORTS:
            return [DEFAULT_PORTS[framework]], Finding(confidence=0.7, evidence=path)
        if "react-scripts" in deps or any(name in deps for name in OTHER_SERVERS):
            return [3000], Finding(confidence=0.6, evidence=path)
        # A server may still exist (bare node:http); only a listen() call proves it.
        listens = next(ctx.search(ctx.sources(*SOURCE_SUFFIXES), r"\.listen\("), None)
        if listens:
            return [3000], Finding(confidence=0.4, evidence=f"{listens[0]}:{listens[1]}")
        return [], Finding(confidence=0.7, evidence=path)

    # --- generation ---------------------------------------------------------

    def facts(self, ctx: DirContext, spec: ServiceSpec) -> dict[str, Any]:
        data = self._package_json(ctx) or {}
        deps = self._dependencies(data)
        scripts = data.get("scripts") or {}
        pm = spec.package_manager or "npm"
        declared = str(data.get("packageManager", ""))
        match = re.match(rf"{pm}@(\d+(?:\.\d+){{0,2}})", declared)
        pm_version = match.group(1) if match else None
        berry = pm == "yarn" and (
            (pm_version is not None and not pm_version.startswith("1")) or ctx.has(".yarnrc.yml")
        )
        if pm == "pnpm" and not pm_version:
            lock = ctx.read("pnpm-lock.yaml") or ""
            version = re.search(r"lockfileVersion:\s*['\"]?(\d+)", lock)
            pm_version = {"5": "7", "6": "8"}.get(version.group(1), "9") if version else "9"
        lockfiles = [name for name, owner in LOCKFILES if owner == pm and ctx.has(name)]

        manifests = ["package.json", *lockfiles]
        npmrc = ctx.read(".npmrc")
        npmrc_has_token = bool(npmrc and re.search(r"_auth|token|password", npmrc, re.IGNORECASE))
        if npmrc is not None and not npmrc_has_token:
            manifests.append(".npmrc")
        for extra in ("pnpm-workspace.yaml", ".yarnrc.yml"):
            if ctx.has(extra):
                manifests.append(extra)

        if pm == "pnpm":
            install = "pnpm install --frozen-lockfile" if lockfiles else "pnpm install"
        elif pm == "yarn":
            if berry:
                install = "yarn install --immutable" if lockfiles else "yarn install"
            else:
                install = "yarn install --frozen-lockfile" if lockfiles else "yarn install"
        else:
            install = "npm ci" if lockfiles else "npm install"

        lifecycle = any(k in scripts for k in ("preinstall", "install", "postinstall", "prepare"))
        local_deps = any(v.startswith(("file:", "link:", "workspace:")) for v in deps.values())
        return {
            "pm": pm,
            "pm_version": pm_version,
            "yarn_berry": berry,
            "manifests": manifests,
            "install_command": install,
            # Install hooks and local packages need the sources to be present.
            "copy_all_before_install": lifecycle or local_deps or ".yarn" in str(ctx.read(".yarnrc.yml")),
            "has_prisma": "prisma" in deps or "@prisma/client" in deps,
            "npmrc_excluded": npmrc_has_token,
        }

    def devcontainer_extensions(self, spec: ServiceSpec) -> list[str]:
        extensions = ["dbaeumer.vscode-eslint", "esbenp.prettier-vscode"]
        if spec.framework == "nestjs":
            extensions.append("firsttris.vscode-jest-runner")
        return extensions

    def post_create_command(self, spec: ServiceSpec, facts: dict[str, Any]) -> str | None:
        return str(facts["install_command"])
