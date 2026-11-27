from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from envup.i18n import set_lang

FIXTURES = Path(__file__).parent / "fixtures"
SNAPSHOTS = Path(__file__).parent / "snapshots"
FIXTURE_NAMES = sorted(p.name for p in FIXTURES.iterdir() if p.is_dir())


@pytest.fixture(autouse=True)
def _chinese_messages():
    set_lang("zh")
    yield
    set_lang("zh")


@pytest.fixture(autouse=True)
def _isolated_user_config(monkeypatch, tmp_path_factory):
    """Tests must never pick up the developer's own LLM settings."""
    for name in ("ENVUP_API_KEY", "ENVUP_BASE_URL", "ENVUP_MODEL", "ENVUP_PROVIDER", "ENVUP_LANG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ENVUP_CONFIG", str(tmp_path_factory.mktemp("config") / "config.toml"))


@pytest.fixture
def make_project(tmp_path):
    """Create a project from a ``{relative path: content}`` mapping."""

    def factory(files: dict[str, str | bytes], name: str = "proj") -> Path:
        root = tmp_path / name
        root.mkdir(parents=True, exist_ok=True)
        for relative, content in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8", newline="\n")
        return root

    return factory


@pytest.fixture
def fixture_copy(tmp_path):
    """A writable copy of one of the sample projects."""

    def factory(name: str) -> Path:
        target = tmp_path / name
        shutil.copytree(
            FIXTURES / name, target, ignore=shutil.ignore_patterns(".envup", "node_modules")
        )
        return target

    return factory
