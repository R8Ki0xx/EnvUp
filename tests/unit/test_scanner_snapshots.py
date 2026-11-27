"""Every sample project must be detected as expected.

``EXPECTED`` states the facts that matter; the snapshot files pin the full
``ProjectProfile``. Refresh them with ``UPDATE_SNAPSHOTS=1 pytest`` and review
the diff before committing.
"""

import json
import os

import pytest
from conftest import FIXTURE_NAMES, FIXTURES, SNAPSHOTS

from envup.models import ProjectProfile
from envup.scanner import scan

# name -> {service: (language, runtime, framework, package manager, ports)}, dependencies
EXPECTED = {
    "java-spring-gradle": ({"app": ("java", "21", "spring-boot", "gradle", [8080])}, set()),
    "java-spring-maven": (
        {"app": ("java", "17", "spring-boot", "maven", [8081])},
        {"mysql", "redis"},
    ),
    "monorepo": (
        {
            "backend": ("python", "3.12", "fastapi", "pip", [8000]),
            "frontend": ("node", "20", "vite", "npm", [5173]),
        },
        {"redis"},
    ),
    "node-express": ({"app": ("node", "20", "express", "npm", [4000])}, {"redis"}),
    "node-nestjs": ({"app": ("node", "22", "nestjs", "npm", [3000])}, set()),
    "node-nextjs": ({"app": ("node", "22", "nextjs", "npm", [3000])}, set()),
    "node-vite": ({"app": ("node", "22", "vite", "pnpm", [5173])}, set()),
    "node-worker": ({"app": ("node", "22", "generic", "npm", [])}, set()),
    "node-yarn-mongo": ({"app": ("node", "22", "express", "yarn", [3000])}, {"mongodb"}),
    "python-django": ({"app": ("python", "3.12", "django", "pip", [8000])}, {"mysql"}),
    "python-fastapi": ({"app": ("python", "3.12", "fastapi", "pip", [8000])}, {"postgresql"}),
    "python-flask": ({"app": ("python", "3.12", "flask", "pip", [5000])}, {"redis"}),
    "python-poetry": ({"app": ("python", "3.12", "flask", "poetry", [5000])}, set()),
    "python-script": ({"app": ("python", "3.12", "script", "pip", [])}, set()),
    "python-uv": ({"app": ("python", "3.12", "fastapi", "uv", [8000])}, set()),
}


def test_enough_sample_projects():
    assert len(FIXTURE_NAMES) >= 10
    assert set(FIXTURE_NAMES) == set(EXPECTED)


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_expected_detection(name):
    profile = scan(FIXTURES / name)
    services, dependencies = EXPECTED[name]
    actual = {
        ("app" if s.path == "." else s.name): (
            s.language,
            s.runtime_version.value,
            s.framework,
            s.package_manager,
            s.ports,
        )
        for s in profile.services
    }
    assert actual == services
    assert {d.type for d in profile.dependencies} == dependencies
    assert all(s.start_command for s in profile.services)


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_snapshot(name):
    profile = scan(FIXTURES / name)
    actual = profile.model_dump(mode="json")
    path = SNAPSHOTS / f"{name}.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        path.parent.mkdir(exist_ok=True)
        text = json.dumps(actual, indent=2, ensure_ascii=False) + "\n"
        path.write_text(text, encoding="utf-8", newline="\n")
    assert path.is_file(), "missing snapshot; run with UPDATE_SNAPSHOTS=1"
    assert actual == json.loads(path.read_text(encoding="utf-8"))
    # The JSON output of ``envup scan --json`` must be a valid ProjectProfile.
    assert ProjectProfile.model_validate(actual) == profile
