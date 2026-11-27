"""Template based generation of the Docker environment."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from envup.errors import EnvUpError
from envup.generator.render import Fallback, GeneratedFile, build_files
from envup.generator.spec import SPEC_NAME, dump_spec, load_spec, profile_to_spec
from envup.generator.writer import WriteResult, write_files
from envup.models import EnvSpec, ProjectProfile
from envup.scanner import scan
from envup.security import excludes_env_files, is_env_example
from envup.workspace import env_is_ignored

__all__ = ["GenerationResult", "generate", "load_spec", "SPEC_NAME"]

# Optional step that improves a low confidence profile (the LLM, when configured).
Completer = Callable[[Path, ProjectProfile], ProjectProfile]


@dataclass
class GenerationResult:
    spec: EnvSpec
    files: WriteResult
    from_existing_spec: bool
    profile: ProjectProfile | None = None
    env_ignored: bool = True
    exposed_contexts: list[str] = field(default_factory=list)


def generate(
    root: Path,
    *,
    target: str = "all",
    force: bool = False,
    rescan: bool = False,
    confirm: Callable[[str], bool] | None = None,
    completer: Completer | None = None,
    fallback: Fallback | None = None,
    profile: ProjectProfile | None = None,
) -> GenerationResult:
    """Generate the environment files of the project at ``root``.

    An existing envup.yaml is authoritative unless ``rescan`` is set.
    """
    root = Path(root)
    if not root.is_dir():
        raise EnvUpError("path_not_found", path=str(root))
    root = root.resolve()
    spec_path = root / SPEC_NAME
    reuse = spec_path.is_file() and not rescan
    if reuse:
        spec = load_spec(spec_path)
        profile = None
    else:
        if profile is None:
            profile = scan(root)
            if completer is not None:
                profile = completer(root, profile)
        spec = profile_to_spec(profile)

    files: list[GeneratedFile] = build_files(root, spec, target, fallback)
    if not reuse:
        files.append(GeneratedFile(SPEC_NAME, dump_spec(spec), "spec"))
    written = write_files(root, files, force=force, confirm=confirm)
    exposed = leaking_dockerignores(root, spec)
    needs_env = any(is_env_example(f.path) for f in files)
    return GenerationResult(
        spec=spec,
        files=written,
        from_existing_spec=reuse,
        profile=profile,
        env_ignored=env_is_ignored(root) if needs_env or (root / ".env").exists() else True,
        exposed_contexts=exposed,
    )


def leaking_dockerignores(root: Path, spec: EnvSpec) -> list[str]:
    """``.dockerignore`` files (existing or missing) that would let .env into an image."""
    result = []
    for path in dict.fromkeys(service.path for service in spec.services.values()):
        relative = ".dockerignore" if path == "." else f"{path}/.dockerignore"
        file = root / relative
        text = file.read_text(encoding="utf-8", errors="replace") if file.is_file() else ""
        if not excludes_env_files(text):
            result.append(relative)
    return result
