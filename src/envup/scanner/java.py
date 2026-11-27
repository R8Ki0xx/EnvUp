"""Java: Maven and Gradle projects, Spring Boot first."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any

from envup.models import Detected, Finding, ServiceProfile, ServiceSpec
from envup.scanner.base import DirContext, Detector

TEMURIN_LTS = ["8", "11", "17", "21", "25"]
DEFAULT_JAVA = "21"
GRADLE_FILES = ("build.gradle", "build.gradle.kts")
ENV_PATTERNS = (r"System\.getenv\(\s*\"([A-Za-z_]\w*)\"",)


def temurin_version(raw: str) -> str | None:
    """Map ``1.8`` / ``19`` / ``17.0.2`` to an LTS major that Temurin publishes."""
    match = re.match(r"^\s*(?:1\.)?(\d+)", raw)
    if not match:
        return None
    major = int(match.group(1))
    return next((v for v in TEMURIN_LTS if int(v) >= major), str(major))


class _Pom:
    def __init__(self, text: str):
        self.valid = True
        try:
            self.root = ET.fromstring(text)
        except ET.ParseError:
            self.root, self.valid = ET.Element("project"), False
        for element in self.root.iter():
            element.tag = element.tag.rsplit("}", 1)[-1]
        properties = self.root.find("properties")
        self.properties = (
            {child.tag: (child.text or "").strip() for child in properties}
            if properties is not None
            else {}
        )

    def resolve(self, value: str) -> str:
        for _ in range(5):
            match = re.fullmatch(r"\$\{(.+)\}", value.strip())
            if not match:
                break
            value = self.properties.get(match.group(1), "")
        return value.strip()

    def dependencies(self) -> list[str]:
        return [
            (d.findtext("artifactId") or "").strip()
            for section in ("dependencies",)
            for d in self.root.findall(f"{section}/dependency")
        ]

    def modules(self) -> list[str]:
        return [(m.text or "").strip() for m in self.root.findall("modules/module")]

    def spring_boot_version(self) -> str | None:
        parent = self.root.find("parent")
        if parent is not None and "org.springframework.boot" in (parent.findtext("groupId") or ""):
            return self.resolve(parent.findtext("version") or "")
        for element in self.root.iter("groupId"):
            if (element.text or "").strip() == "org.springframework.boot":
                return self.properties.get("spring-boot.version", "")
        return None


class JavaDetector(Detector):
    language = "java"
    template = "java.Dockerfile.j2"
    service_packages = {
        "mysql-connector-j": "mysql",
        "mysql-connector-java": "mysql",
        "mariadb-java-client": "mysql",
        "postgresql": "postgresql",
        "r2dbc-postgresql": "postgresql",
        "spring-boot-starter-data-redis": "redis",
        "spring-boot-starter-data-redis-reactive": "redis",
        "jedis": "redis",
        "lettuce-core": "redis",
        "redisson-spring-boot-starter": "redis",
        "spring-boot-starter-data-mongodb": "mongodb",
        "spring-boot-starter-data-mongodb-reactive": "mongodb",
        "mongodb-driver-sync": "mongodb",
    }

    def matches(self, ctx: DirContext) -> bool:
        return ctx.has("pom.xml") or any(ctx.has(name) for name in GRADLE_FILES)

    def _gradle_file(self, ctx: DirContext) -> str | None:
        return next((name for name in GRADLE_FILES if ctx.has(name)), None)

    def _modules(self, ctx: DirContext) -> list[str]:
        if ctx.has("pom.xml"):
            names = _Pom(ctx.read("pom.xml") or "").modules()
        else:
            settings = ctx.read("settings.gradle") or ctx.read("settings.gradle.kts") or ""
            names = []
            for line in settings.splitlines():
                if line.strip().startswith("include"):
                    names += [n.lstrip(":").replace(":", "/") for n in re.findall(r"['\"]([^'\"]+)['\"]", line)]
        return [n.strip("/") for n in names if re.fullmatch(r"[\w./\-]+", n) and ".." not in n]

    def owned_subdirs(self, ctx: DirContext) -> list[str]:
        return [ctx.path(name) for name in self._modules(ctx)]

    def _build_files(self, ctx: DirContext) -> list[str]:
        wanted = ("pom.xml", *GRADLE_FILES)
        return [p for p in ctx.all_files() if p.rsplit("/", 1)[-1] in wanted]

    def dependency_sources(self, ctx: DirContext) -> list[tuple[str, str]]:
        result = []
        for path in self._build_files(ctx):
            text = ctx.files.read(path) or ""
            if path.endswith("pom.xml"):
                for name in _Pom(text).dependencies():
                    result.append(
                        (name, ctx.files.evidence(path, rf"<artifactId>\s*{re.escape(name)}\s*<"))
                    )
            else:
                for number, line in enumerate(text.splitlines(), start=1):
                    for name in re.findall(r"['\"][\w.\-]+:([\w.\-]+)(?::[^'\"]*)?['\"]", line):
                        result.append((name, f"{path}:{number}"))
        return result

    def detect(self, ctx: DirContext) -> ServiceProfile:
        maven = ctx.has("pom.xml")
        build_file = ctx.path("pom.xml" if maven else self._gradle_file(ctx) or "build.gradle")
        pom = _Pom(ctx.read("pom.xml") or "") if maven else None
        findings = {
            "language": Finding(
                confidence=0.3 if pom and not pom.valid else 1.0, evidence=build_file
            )
        }
        pm = "maven" if maven else "gradle"
        findings["package_manager"] = Finding(confidence=1.0, evidence=build_file)

        boot_evidence, boot_version = self._spring_boot(ctx)
        main_class = next(
            ctx.search(ctx.sources(".java", ".kt"), r"@SpringBootApplication\b"), None
        )
        spring = bool(boot_evidence or main_class)
        framework = "spring-boot" if spring else "generic"
        findings["framework"] = Finding(
            confidence=0.95 if spring else 0.6, evidence=boot_evidence or build_file
        )
        runtime = self._runtime(ctx, pom, boot_version)

        wrapper = "mvnw" if maven else "gradlew"
        if maven:
            tool = "./mvnw" if ctx.has(wrapper) else "mvn"
            build = f"{tool} -B package -DskipTests"
        else:
            tool = "./gradlew" if ctx.has(wrapper) else "gradle"
            task = "bootJar" if spring else "build -x test"
            build = f"{tool} {task} --no-daemon"
        evidence = f"{main_class[0]}:{main_class[1]}" if main_class else build_file
        findings["start_command"] = Finding(
            confidence=0.9 if spring else 0.5, evidence=evidence
        )

        ports, findings["ports"] = self._ports(ctx, spring)
        configs = self._config_files(ctx)
        env_vars, findings["env_vars"] = ctx.collect_env_vars(
            ctx.sources(".java", ".kt"), ENV_PATTERNS
        )
        for path, line, match in ctx.search(configs, r"\$\{([A-Z][A-Z0-9_]*)(?::[^}]*)?\}"):
            env_vars = sorted({*env_vars, match.group(1)})
            if not findings["env_vars"].evidence:
                findings["env_vars"] = Finding(confidence=0.9, evidence=f"{path}:{line}")
        env_vars = [name for name in env_vars if name not in ("PORT", "SERVER_PORT")]

        return ServiceProfile(
            name="app",
            path=ctx.directory,
            language=self.language,
            runtime_version=runtime,
            framework=framework,
            package_manager=pm,
            build_command=build,
            start_command="java -jar target/app.jar",
            ports=ports,
            env_vars=env_vars,
            packages=list(dict.fromkeys(name for name, _ in self.dependency_sources(ctx) if name)),
            findings=findings,
        )

    def _spring_boot(self, ctx: DirContext) -> tuple[str, str]:
        """``(evidence, version)``; both empty when Spring Boot is not used."""
        for path in self._build_files(ctx):
            text = ctx.files.read(path) or ""
            if path.endswith("pom.xml"):
                version = _Pom(text).spring_boot_version()
                if version is not None:
                    return ctx.files.evidence(path, r"org\.springframework\.boot"), version
            else:
                if "org.springframework.boot" in text:
                    match = re.search(
                        r"org\.springframework\.boot['\"]\)?\s+version\s*\(?\s*['\"]([\d.]+)", text
                    )
                    return (
                        ctx.files.evidence(path, r"org\.springframework\.boot"),
                        match.group(1) if match else "",
                    )
        return "", ""

    def _runtime(self, ctx: DirContext, pom: _Pom | None, boot_version: str) -> Detected[str]:
        found = ctx.find_up(".java-version")
        if found:
            version = temurin_version((ctx.files.read(found) or "").strip())
            if version:
                return Detected(value=version, confidence=0.95, evidence=f"{found}:1")
        for path in self._build_files(ctx):
            text = ctx.files.read(path) or ""
            candidates: list[tuple[str, str, float]] = []
            if path.endswith("pom.xml"):
                parsed = _Pom(text)
                for key in (
                    "java.version",
                    "maven.compiler.release",
                    "maven.compiler.source",
                    "maven.compiler.target",
                ):
                    if key in parsed.properties:
                        value = parsed.resolve(parsed.properties[key])
                        candidates.append((value, rf"<{re.escape(key)}>", 0.95))
                for tag in ("release", "source"):
                    for element in parsed.root.findall(f"build/plugins/plugin/configuration/{tag}"):
                        value = parsed.resolve(element.text or "")
                        candidates.append((value, rf"<{tag}>", 0.9))
            else:
                for pattern, confidence in (
                    (r"JavaLanguageVersion\.of\(\s*(\d+)", 0.95),
                    (r"jvmToolchain\(\s*(\d+)", 0.95),
                    (r"sourceCompatibility\s*=?\s*['\"]?(?:JavaVersion\.VERSION_)?([\d._]+)", 0.9),
                    (r"targetCompatibility\s*=?\s*['\"]?(?:JavaVersion\.VERSION_)?([\d._]+)", 0.85),
                ):
                    match = re.search(pattern, text)
                    if match:
                        candidates.append((match.group(1).replace("_", "."), pattern, confidence))
            for raw, pattern, confidence in candidates:
                version = temurin_version(raw)
                if version:
                    return Detected(
                        value=version,
                        confidence=confidence,
                        evidence=ctx.files.evidence(path, pattern),
                    )
        if boot_version.startswith(("3.", "4.")):
            return Detected(value="17", confidence=0.7, evidence=ctx.path("pom.xml" if pom else "build.gradle"))
        return Detected(value=DEFAULT_JAVA, confidence=0.4, evidence="")

    def _config_files(self, ctx: DirContext) -> list[str]:
        return [
            p
            for p in ctx.all_files()
            if re.search(r"src/main/resources/(?:config/)?(application|bootstrap)[\w\-]*\.(ya?ml|properties)$", p)
        ]

    def _ports(self, ctx: DirContext, spring: bool) -> tuple[list[int], Finding]:
        configs = sorted(self._config_files(ctx), key=lambda p: ("-" in p.rsplit("/", 1)[-1], p))
        value = r"(?:\$\{[A-Z0-9_]+:)?(\d{2,5})"
        for path in configs:
            if path.endswith(".properties"):
                hit = ctx.first_port([path], [rf"^\s*server\.port\s*[=:]\s*{value}"])
                if hit:
                    return [hit[0]], Finding(confidence=0.95, evidence=hit[1])
                continue
            # YAML: find "port" directly below the top level "server" key.
            inside, indent = False, None
            for number, line in enumerate((ctx.files.read(path) or "").splitlines(), start=1):
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                if not line[0].isspace():
                    inside, indent = line.startswith("server:"), None
                    if line.startswith("---"):
                        inside = False
                    continue
                if inside:
                    width = len(line) - len(line.lstrip())
                    indent = indent or width
                    match = re.match(rf"port\s*:\s*['\"]?{value}", line.strip())
                    if width == indent and match:
                        return [int(match.group(1))], Finding(confidence=0.95, evidence=f"{path}:{number}")
        if spring:
            web = any(
                name.startswith(("spring-boot-starter-web", "spring-boot-starter-webflux", "spring-boot-starter-actuator"))
                for name, _ in self.dependency_sources(ctx)
            )
            return [8080], Finding(confidence=0.7 if web else 0.6, evidence="")
        return [], Finding(confidence=0.5, evidence="")

    # --- generation ----------------------------------------------------------

    def facts(self, ctx: DirContext, spec: ServiceSpec) -> dict[str, Any]:
        maven = (spec.package_manager or ("maven" if ctx.has("pom.xml") else "gradle")) == "maven"
        wrapper = "mvnw" if maven else "gradlew"
        modules = self._modules(ctx)
        app_module = ""
        if modules:
            hit = next(ctx.search(ctx.sources(".java", ".kt"), r"@SpringBootApplication\b"), None)
            if hit:
                relative = hit[0].removeprefix("" if ctx.directory == "." else ctx.directory + "/")
                app_module = next((m for m in modules if relative.startswith(m + "/")), "")
        files = (
            ["pom.xml"]
            if maven
            else [
                n
                for n in (*GRADLE_FILES, "settings.gradle", "settings.gradle.kts", "gradle.properties")
                if ctx.has(n)
            ]
        )
        wrapper_dir = ".mvn" if maven else "gradle"
        has_wrapper_dir = any(p.startswith(ctx.path(wrapper_dir) + "/") for p in ctx.files.files)
        gradle_version = "8.14.3"
        return {
            "maven": maven,
            "has_wrapper": ctx.has(wrapper),
            "wrapper": wrapper,
            "wrapper_dir": wrapper_dir if has_wrapper_dir else None,
            "build_files": files,
            "multi_module": bool(modules),
            "jar_dir": (app_module + "/" if app_module else "")
            + ("target" if maven else "build/libs"),
            "gradle_version": gradle_version,
        }

    def devcontainer_extensions(self, spec: ServiceSpec) -> list[str]:
        extensions = ["vscjava.vscode-java-pack"]
        if spec.framework == "spring-boot":
            extensions.append("vmware.vscode-spring-boot")
        return extensions
