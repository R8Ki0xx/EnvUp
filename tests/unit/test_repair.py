"""The repair loop with a scripted LLM and a scripted Docker."""

import json

import pytest
from test_llm import GITHUB_TOKEN, Scripted
from test_verifier import FakeDocker

from envup.console import Output
from envup.generator import generate
from envup.llm.client import LLMClient
from envup.verifier import health as health_module
from envup.verifier import session as session_module
from envup.verifier.docker import ContainerState
from envup.verifier.fixer import verify_loop
from envup.verifier.repair import AutoRepairer, editable_files
from envup.verifier.session import VerifySession


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    monkeypatch.setattr(session_module, "port_in_use", lambda port: False)
    real = health_module.wait_healthy

    def fast(checks, states, timeout, **kwargs):
        kwargs.update(probe=lambda port: 200, sleep=lambda seconds: None, stable_seconds=0)
        return real(checks, states, timeout, **kwargs)

    monkeypatch.setattr(session_module, "wait_healthy", fast)


@pytest.fixture
def project(fixture_copy):
    root = fixture_copy("node-worker")
    generate(root)
    return root


def run(root, replies, builds, max_retries=3, build_output="ERROR: boom"):
    provider = Scripted(*replies)
    docker = FakeDocker(
        builds=builds, states=[ContainerState("node-worker", "running")], build_output=build_output
    )
    session = VerifySession(root, Output(), docker=docker)
    repairer = AutoRepairer(LLMClient(provider))
    result = verify_loop(session, repairer=repairer, max_retries=max_retries)
    return result, provider


def change(path, content, reason="fix"):
    return {"diagnosis": "诊断", "changes": [{"path": path, "content": content, "reason": reason}]}


def dockerfile(root):
    return (root / "Dockerfile").read_text(encoding="utf-8")


def test_fix_is_applied_shown_and_recorded(project, capsys):
    fixed = dockerfile(project).replace("node:22", "node:20")
    log = f"ERROR: unsupported engine, token {GITHUB_TOKEN}"
    result, provider = run(project, [change("Dockerfile", fixed)], [False, True], build_output=log)
    assert result.ok and result.changed_files == ["Dockerfile"]
    assert "node:20" in dockerfile(project)
    round_one = result.run_dir / "round-1"
    assert "+FROM node:20" in (round_one / "changes.diff").read_text(encoding="utf-8")
    assert "node:22" in (round_one / "before" / "Dockerfile").read_text(encoding="utf-8")
    assert (round_one / "llm1-request-1.json").is_file()
    assert (round_one / "llm1-response-1.json").is_file()
    assert "+FROM node:20" in capsys.readouterr().out
    sent = provider.prompts[0][1]
    assert "unsupported engine" in sent and GITHUB_TOKEN not in sent
    assert "file Dockerfile" in sent and "directory tree" in sent
    # Source code is never part of the request.
    assert "setInterval" not in sent
    assert GITHUB_TOKEN not in (round_one / "build.log").read_text(encoding="utf-8")


def test_env_file_content_never_reaches_the_llm_or_the_logs(project):
    (project / ".env").write_text("WORKER_NAME=very-private-value\n", encoding="utf-8")
    fixed = dockerfile(project).replace("node:22", "node:20")
    result, provider = run(project, [change("Dockerfile", fixed)], [False, True])
    everything = json.dumps(provider.prompts)
    everything += "".join(
        p.read_text(encoding="utf-8") for p in result.run_dir.rglob("*") if p.is_file()
    )
    assert "very-private-value" not in everything


def test_source_files_cannot_be_changed(project):
    source = (project / "worker.js").read_text(encoding="utf-8")
    reply = change("worker.js", "process.exit(0)\n")
    result, provider = run(project, [reply, reply], [False])
    assert not result.ok and len(result.attempts) == 1
    assert (project / "worker.js").read_text(encoding="utf-8") == source
    assert "rejected changes" in provider.prompts[1][1]


@pytest.mark.parametrize("path", ["../outside", "package.json", ".env", ".devcontainer/devcontainer.json"])
def test_other_paths_are_rejected(project, path):
    result, _ = run(project, [change(path, "x"), change(path, "x")], [False])
    assert not result.ok and not result.changed_files
    assert not (project.parent / "outside").exists()


def test_hand_written_dockerfile_is_not_editable(project):
    (project / "Dockerfile").write_text("FROM node:22\n", encoding="utf-8")
    assert "Dockerfile" not in editable_files(project)
    assert "compose.yaml" in editable_files(project)


def test_unsafe_change_is_rejected_then_a_safe_one_applied(project):
    unsafe = dockerfile(project).replace("node:22", "evil/node:1")
    safe = dockerfile(project).replace("node:22", "node:20")
    result, _ = run(project, [change("Dockerfile", unsafe), change("Dockerfile", safe)], [False, True])
    assert result.ok and "evil" not in dockerfile(project)


def test_source_issue_is_reported_without_changes(project):
    reply = {"diagnosis": "worker.js 有语法错误", "is_source_issue": True, "suggestions": ["修复语法"]}
    result, _ = run(project, [reply], [False])
    assert result.source_issue and result.suggestions == ["修复语法"] and not result.changed_files


def test_three_rounds_then_stop_and_no_repeats(project):
    base = dockerfile(project)
    replies = [change("Dockerfile", base.replace("node:22", f"node:{v}")) for v in (20, 18, 16)]
    result, provider = run(project, replies, [False] * 5)
    assert len(result.attempts) == 4 and not result.ok
    assert "previous attempts" in provider.prompts[2][1]
    assert result.explanation == "诊断"


def test_repeating_an_earlier_change_is_rejected(project):
    base = dockerfile(project)
    a = change("Dockerfile", base.replace("node:22", "node:20"))
    b = change("Dockerfile", base.replace("node:22", "node:18"))
    result, _ = run(project, [a, b, a, a], [False] * 5)
    assert len(result.attempts) == 3


def test_changing_only_envup_yaml_regenerates_the_derived_files(project):
    spec = (project / "envup.yaml").read_text(encoding="utf-8").replace("'22'", "'20'")
    result, _ = run(project, [change("envup.yaml", spec)], [False, True])
    assert result.ok and "node:20-bookworm-slim" in dockerfile(project)
    assert set(result.changed_files) == {"envup.yaml", "Dockerfile"}


def test_llm_failure_ends_the_loop_cleanly(project, capsys):
    result, _ = run(project, ["not json", "still not"], [False])
    assert not result.ok and "自动修复失败" in capsys.readouterr().out


def test_platform_rule_works_without_an_llm(fixture_copy):
    root = fixture_copy("java-spring-maven")
    generate(root)
    compose = root / "compose.yaml"
    compose.write_text(compose.read_text(encoding="utf-8").replace("mysql:8.0", "mysql:8.1"), encoding="utf-8")
    log = "ERROR: no matching manifest for linux/arm64/v8 in the manifest list entries: mysql"
    docker = FakeDocker(
        builds=[False, True],
        states=[ContainerState(n, "running", health=h) for n, h in
                (("java-spring-maven", ""), ("mysql", "healthy"), ("redis", "healthy"))],
        build_output=log,
    )
    session = VerifySession(root, Output(), docker=docker)
    result = verify_loop(session, repairer=AutoRepairer())
    assert result.ok and "platform: linux/amd64" in compose.read_text(encoding="utf-8")


def test_without_llm_nothing_else_is_repaired(project, capsys):
    docker = FakeDocker(builds=[False])
    result = verify_loop(VerifySession(project, Output(), docker=docker), repairer=AutoRepairer())
    assert len(result.attempts) == 1 and "未配置 LLM" in capsys.readouterr().out
