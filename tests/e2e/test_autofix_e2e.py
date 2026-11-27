"""M4 acceptance: deliberately broken configuration is repaired within three rounds.

By default a scripted provider returns the correct file, which proves the loop
against a real Docker daemon. To run the same cases with your own model, set the
usual ``ENVUP_API_KEY`` / ``ENVUP_BASE_URL`` / ``ENVUP_MODEL`` variables plus
``ENVUP_E2E_LLM=1``.
"""

import os
import re

import pytest

from envup.console import Output
from envup.generator import generate
from envup.llm.client import LLMClient
from envup.llm.config import LLMConfig, load_config
from envup.llm.provider import Completion, LLMProvider, create_provider
from envup.verifier.fixer import verify_loop
from envup.verifier.repair import AutoRepairer
from envup.verifier.session import VerifySession

pytestmark = pytest.mark.docker

# Read at import time: the test fixtures hide the user's settings afterwards.
REAL_CONFIG = load_config() if os.environ.get("ENVUP_E2E_LLM") else None


class Scripted(LLMProvider):
    def __init__(self, reply: str):
        super().__init__(LLMConfig("openai", "unused", "https://unused.invalid", "scripted"))
        self.reply = reply

    def request(self, system, user):
        raise NotImplementedError

    def parse(self, data):
        raise NotImplementedError

    def complete(self, system, user):
        return Completion(self.reply)


def wrong_node_version(dockerfile: str) -> str:
    return dockerfile.replace("node:22-bookworm-slim", "node:99-bookworm-slim")


def missing_system_library(dockerfile: str) -> str:
    broken = re.sub(r"^RUN apt-get .*build-essential.*$", "", dockerfile, flags=re.MULTILINE)
    return broken


@pytest.mark.parametrize(
    "fixture, damage",
    [("node-worker", wrong_node_version), ("python-django", missing_system_library)],
    ids=["wrong-node-version", "missing-system-library"],
)
def test_broken_configuration_is_repaired(fixture, damage, fixture_copy):
    root = fixture_copy(fixture)
    generate(root)
    path = root / "Dockerfile"
    correct = path.read_text(encoding="utf-8")
    broken = damage(correct)
    assert broken != correct
    path.write_bytes(broken.encode("utf-8"))

    if REAL_CONFIG is not None:
        provider: LLMProvider = create_provider(REAL_CONFIG)
    else:
        reply = {
            "diagnosis": "scripted repair",
            "changes": [{"path": "Dockerfile", "content": correct, "reason": "restore"}],
        }
        import json

        provider = Scripted(json.dumps(reply))

    session = VerifySession(root, Output(), timeout=900)
    # Restoring a RUN line needs consent; the test plays the user who agrees.
    repairer = AutoRepairer(LLMClient(provider), approve=lambda: True)
    result = verify_loop(session, repairer=repairer, max_retries=3)
    failure = result.attempts[-1].failure
    assert result.ok, f"{failure.stage}/{failure.reason}\n{failure.log[-3000:]}"
    assert 2 <= len(result.attempts) <= 4
    assert not result.attempts[0].ok
    assert (result.attempts[0].directory / "changes.diff").read_text(encoding="utf-8")
