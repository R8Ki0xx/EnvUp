"""Data models shared by the scanner, the generator and the verifier."""

from __future__ import annotations

import re
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator

LOW_CONFIDENCE = 0.6

T = TypeVar("T")

DependencyType = Literal["mysql", "postgresql", "redis", "mongodb"]

DEFAULT_DEPENDENCY_VERSIONS: dict[str, str] = {
    "mysql": "8.0",
    "postgresql": "16",
    "redis": "7",
    "mongodb": "7",
}


class Detected(BaseModel, Generic[T]):
    value: T
    confidence: float = Field(ge=0, le=1)
    evidence: str = ""


class Finding(BaseModel):
    """How sure we are about one field of a service, and why."""

    confidence: float = Field(ge=0, le=1)
    evidence: str = ""


class ServiceProfile(BaseModel):
    name: str
    path: str = "."
    language: str
    runtime_version: Detected[str]
    framework: str
    package_manager: str | None = None
    build_command: str | None = None
    start_command: str | None = None
    stage: Literal["runtime", "dev"] = "runtime"
    ports: list[int] = Field(default_factory=list)
    env_vars: list[str] = Field(default_factory=list)
    packages: list[str] = Field(default_factory=list)
    findings: dict[str, Finding] = Field(default_factory=dict)

    def low_confidence_fields(self) -> list[str]:
        fields = [k for k, v in self.findings.items() if v.confidence < LOW_CONFIDENCE]
        if self.runtime_version.confidence < LOW_CONFIDENCE:
            fields.insert(0, "runtime_version")
        return fields


class DependencyProfile(BaseModel):
    type: DependencyType
    version: str
    confidence: float = Field(ge=0, le=1)
    evidence: str = ""
    used_by: list[str] = Field(default_factory=list)


class ProjectProfile(BaseModel):
    services: list[ServiceProfile] = Field(default_factory=list)
    dependencies: list[DependencyProfile] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ServiceSpec(BaseModel):
    """One service as described in envup.yaml (hand editable)."""

    model_config = ConfigDict(extra="forbid")

    path: str = "."
    language: str
    runtime: str
    framework: str = "generic"
    package_manager: str | None = None
    build: str | None = None
    start: str | None = None
    stage: Literal["runtime", "dev"] = "runtime"
    ports: list[int] = Field(default_factory=list)
    env: list[str] = Field(default_factory=list)
    environment: dict[str, str] = Field(default_factory=dict)
    depends_on: list[DependencyType] = Field(default_factory=list)
    system_packages: list[str] = Field(default_factory=list)

    @field_validator("runtime", mode="before")
    @classmethod
    def _runtime_as_text(cls, value: object) -> object:
        return str(value) if isinstance(value, (int, float)) else value

    @field_validator("environment", mode="before")
    @classmethod
    def _environment_as_text(cls, value: object) -> object:
        if isinstance(value, dict):
            return {str(k): "" if v is None else str(v) for k, v in value.items()}
        return value

    @field_validator("path")
    @classmethod
    def _path_stays_inside(cls, value: str) -> str:
        cleaned = value.replace("\\", "/").strip() or "."
        parts = cleaned.split("/")
        if cleaned.startswith("/") or ":" in parts[0] or ".." in parts:
            raise ValueError("path must be relative to the project root")
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        return cleaned.rstrip("/") or "."

    @field_validator("runtime")
    @classmethod
    def _runtime_is_a_tag(cls, value: str) -> str:
        if value == "latest" or not re.fullmatch(r"\d[\w.\-]*", value):
            raise ValueError(f"runtime must be an explicit version such as '20': {value!r}")
        return value

    @field_validator("start", "build")
    @classmethod
    def _single_line(cls, value: str | None) -> str | None:
        if value is not None and ("\n" in value or "\r" in value):
            raise ValueError("value must be a single line")
        return value

    @field_validator("ports")
    @classmethod
    def _port_range(cls, value: list[int]) -> list[int]:
        for port in value:
            if not 0 < port < 65536:
                raise ValueError(f"invalid port: {port}")
        return value

    @field_validator("env")
    @classmethod
    def _env_names(cls, value: list[str]) -> list[str]:
        for name in value:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError(f"invalid environment variable name: {name!r}")
        return value

    @field_validator("system_packages")
    @classmethod
    def _safe_package_names(cls, value: list[str]) -> list[str]:
        for name in value:
            if not re.fullmatch(r"[a-z0-9][a-z0-9+.\-]*", name):
                raise ValueError(f"invalid system package name: {name!r}")
        return value


class EnvSpec(BaseModel):
    """Content of envup.yaml."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    services: dict[str, ServiceSpec]
    dependencies: dict[DependencyType, str] = Field(default_factory=dict)
    env_file: str = ".env"

    @field_validator("dependencies", mode="before")
    @classmethod
    def _versions_as_text(cls, value: object) -> object:
        if value is None:
            return {}
        if isinstance(value, dict):
            return {k: str(v) for k, v in value.items()}
        return value

    @field_validator("dependencies")
    @classmethod
    def _explicit_tags(cls, value: dict[str, str]) -> dict[str, str]:
        for version in value.values():
            if version == "latest" or not re.fullmatch(r"\d[\w.\-]*", version):
                raise ValueError(f"dependency version must be an explicit tag: {version!r}")
        return value

    @field_validator("services")
    @classmethod
    def _service_names(cls, value: dict[str, ServiceSpec]) -> dict[str, ServiceSpec]:
        if not value:
            raise ValueError("at least one service is required")
        for name in value:
            if not re.fullmatch(r"[a-z0-9][a-z0-9_\-]*", name):
                raise ValueError(f"invalid service name: {name!r}")
        return value

    @field_validator("env_file")
    @classmethod
    def _env_file_is_dotenv(cls, value: str) -> str:
        if value != ".env":
            raise ValueError("env_file must be '.env'")
        return value
