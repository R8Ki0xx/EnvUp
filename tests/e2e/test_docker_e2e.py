"""End to end: template output must build and start with a real Docker daemon.

Run with ``uv run pytest -m docker``. Limit the samples with
``ENVUP_E2E=node-worker,python-script``.
"""

import os

import pytest
from conftest import FIXTURE_NAMES

from envup.console import Output
from envup.generator import generate
from envup.verifier.docker import DockerCLI
from envup.verifier.fixer import verify_loop
from envup.verifier.session import VerifySession

pytestmark = pytest.mark.docker

SELECTED = [
    name
    for name in FIXTURE_NAMES
    if not os.environ.get("ENVUP_E2E") or name in os.environ["ENVUP_E2E"].split(",")
]


@pytest.fixture(scope="module", autouse=True)
def _daemon():
    if DockerCLI().info() is None:
        pytest.fail("the Docker daemon is not reachable")


@pytest.mark.parametrize("name", SELECTED)
def test_template_output_passes_on_the_first_attempt(name, fixture_copy):
    root = fixture_copy(name)
    generate(root)
    session = VerifySession(root, Output(), timeout=900)
    result = verify_loop(session)
    failure = result.attempts[-1].failure
    assert result.ok, f"{failure.stage}/{failure.reason} {failure.services}\n{failure.log[-4000:]}"
    assert len(result.attempts) == 1
    left = DockerCLI().capture(["ps", "-a", "--format", "{{.Names}}", "--filter", f"label=com.docker.compose.project={result.project}"])
    assert not left.output.strip()
