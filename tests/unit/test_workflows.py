"""init, up, down, commit and the --json contract."""

import json
import shutil
import subprocess
import sys

import pytest
from test_llm import Scripted
from test_verifier import FakeDocker
from typer.testing import CliRunner

import envup.cli
from envup import runtime
from envup.cli import build_app, main
from envup.console import Output
from envup.errors import EnvUpError
from envup.generator import generate
from envup.gitops import commit, plan_commit
from envup.llm.assist import Assistant
from envup.llm.client import LLMClient
from envup.verifier import health as health_module
from envup.verifier import session as session_module
from envup.verifier.docker import CommandResult, ContainerState
from envup.verifier.session import VerifySession
from envup.workspace import add_ignore_entry, env_is_ignored

runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    monkeypatch.setattr(session_module, "port_in_use", lambda port: False)
    real = health_module.wait_healthy

    def fast(checks, states, timeout, **kwargs):
        kwargs.update(probe=lambda port: 200, sleep=lambda seconds: None, stable_seconds=0)
        return real(checks, states, timeout, **kwargs)

    monkeypatch.setattr(session_module, "wait_healthy", fast)


def use_docker(monkeypatch, docker):
    monkeypatch.setattr(
        envup.cli,
        "VerifySession",
        lambda root, out, **kw: VerifySession(root, out, docker=docker, **kw),
    )


def invoke(*args):
    return runner.invoke(build_app(), [str(a) for a in args])


# --- init ---------------------------------------------------------------------------


def test_init_scans_generates_and_verifies(fixture_copy, monkeypatch):
    root = fixture_copy("node-worker")
    docker = FakeDocker(states=[ContainerState("node-worker", "running")])
    use_docker(monkeypatch, docker)
    result = invoke("init", root, "--yes", "--json")
    payload = json.loads(result.stdout)
    assert result.exit_code == 0, result.output
    assert payload["ok"] and "compose.yaml" in payload["generate"]["written"]
    assert payload["verify"]["ok"] and payload["llm_usage"]["requests"] == 0
    again = invoke("init", root, "--yes")
    assert again.exit_code == 0
    assert "envup.yaml" in again.output and "0 token" in again.output


def test_init_requires_yes_without_a_terminal(fixture_copy):
    root = fixture_copy("node-worker")
    result = invoke("init", root)
    assert result.exit_code == 1 and "--yes" in result.output
    assert not (root / "compose.yaml").exists()


def test_init_reports_missing_docker_after_generating(fixture_copy, monkeypatch):
    root = fixture_copy("node-worker")

    class NoDocker(FakeDocker):
        def require(self):
            raise EnvUpError("docker_not_running", exit_code=2, detail="")

    use_docker(monkeypatch, NoDocker())
    result = invoke("init", root, "--yes")
    assert result.exit_code == 2 and "已经生成" in result.output
    assert (root / "compose.yaml").exists()


def test_init_verification_failure_exit_code(fixture_copy, monkeypatch):
    root = fixture_copy("node-worker")
    use_docker(monkeypatch, FakeDocker(builds=[False]))
    assert invoke("init", root, "--yes", "--no-llm").exit_code == 3


def test_init_shows_token_usage(make_project, monkeypatch):
    root = make_project({"requirements.txt": "fastapi\n"}, name="api")
    provider = Scripted(
        {"services": [{"name": "api", "start_command": "uvicorn app:app --host 0.0.0.0 --port 8000"}]},
        usage=(123, 45),
    )
    helper = {}

    def build(out, no_llm):
        helper["a"] = Assistant(LLMClient(provider), out)
        return helper["a"]

    monkeypatch.setattr(envup.cli, "build_assistant", build)
    use_docker(monkeypatch, FakeDocker(states=[ContainerState("api", "running")]))
    result = invoke("init", root, "--yes")
    assert result.exit_code == 0, result.output
    assert "123" in result.output and "45" in result.output


def test_init_without_services(make_project):
    result = invoke("init", make_project({"readme.txt": "x"}), "--yes")
    assert result.exit_code == 1 and "没有识别出" in result.output


def test_yes_does_not_ask_about_gitignore(fixture_copy, monkeypatch):
    root = fixture_copy("node-worker")
    use_docker(monkeypatch, FakeDocker(states=[ContainerState("node-worker", "running")]))
    monkeypatch.setattr("envup.console.stdin_is_terminal", lambda: True)
    asked = []
    monkeypatch.setattr(Output, "confirm", lambda self, q, **kw: asked.append(q) or True)
    assert invoke("init", root, "--yes").exit_code == 0
    assert asked == []


def test_the_null_device_is_not_a_terminal():
    code = "from envup.console import stdin_is_terminal as t; print(t())"
    done = subprocess.run(
        [sys.executable, "-c", code], stdin=subprocess.DEVNULL, capture_output=True, check=True
    )
    assert done.stdout.strip() == b"False"


# --- up / down ----------------------------------------------------------------------


class RuntimeDocker(FakeDocker):
    def __init__(self, leftovers="", ok=True):
        super().__init__()
        self.leftovers, self.ok = leftovers, ok

    def stream(self, args, **kwargs):
        self.calls.append(args)
        return CommandResult(0 if self.ok else 1, "")

    def capture(self, args, **kwargs):
        return CommandResult(0, self.leftovers)


@pytest.fixture
def generated(fixture_copy):
    root = fixture_copy("node-express")
    generate(root)
    return root


def test_up_passes_flags_and_prints_urls(generated, monkeypatch, capsys):
    commands = []
    monkeypatch.setattr(runtime, "_passthrough", lambda cmd, root: commands.append(cmd) or 0)
    result = runtime.up(generated, Output(), build=True, detach=True, docker=RuntimeDocker())
    assert commands[0][-3:] == ["up", "--build", "-d"]
    assert result["urls"] == {"node-express": "http://localhost:4000"}
    text = capsys.readouterr().out
    assert ".env.example" in text and "localhost:4000" in text


def test_up_in_json_mode_detaches_and_failures_raise(generated):
    docker = RuntimeDocker()
    runtime.up(generated, Output(json_mode=True), docker=docker)
    assert "-d" in docker.calls[0]
    with pytest.raises(EnvUpError) as caught:
        runtime.up(generated, Output(json_mode=True), docker=RuntimeDocker(ok=False))
    assert caught.value.code == "up_failed"


def test_down_also_removes_verification_leftovers(generated):
    docker = RuntimeDocker(leftovers="abc123\n")
    result = runtime.down(generated, Output(), volumes=True, docker=docker)
    assert result == {"ok": True, "volumes_removed": True, "verify_cleaned": True}
    assert "--volumes" in docker.calls[0]
    assert "node-express-envup-verify" in docker.calls[1]
    plain = RuntimeDocker()
    runtime.down(generated, Output(), docker=plain)
    assert len(plain.calls) == 1 and "--volumes" not in plain.calls[0]
    with pytest.raises(EnvUpError):
        runtime.down(generated, Output(), docker=RuntimeDocker(ok=False))


@pytest.mark.parametrize("content, code", [(None, "no_compose"), ("a: [", "compose_invalid"), ("a: 1", "compose_invalid")])
def test_up_needs_a_valid_compose_file(make_project, content, code):
    root = make_project({"x": ""} if content is None else {"compose.yaml": content})
    with pytest.raises(EnvUpError) as caught:
        runtime.up(root, Output(), docker=RuntimeDocker())
    assert caught.value.code == code


def test_passthrough_returns_the_exit_code(tmp_path):
    assert runtime._passthrough([sys.executable, "-c", "raise SystemExit(5)"], tmp_path) == 5


def test_up_down_commands(generated, monkeypatch):
    monkeypatch.setattr(runtime, "DockerCLI", RuntimeDocker)
    up = invoke("up", generated, "-d", "--json")
    down = invoke("down", generated, "--volumes", "--json")
    assert json.loads(up.stdout)["ok"] and json.loads(down.stdout)["volumes_removed"]


# --- commit ---------------------------------------------------------------------------


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, encoding="utf-8"
    ).stdout


@pytest.fixture
def repo(fixture_copy):
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    root = fixture_copy("node-express")
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    git(root, "config", "core.autocrlf", "false")
    (root / ".gitignore").write_text(".env\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "initial")
    generate(root)
    return root


def test_commit_includes_only_generated_files(repo):
    (repo / "server.js").write_text("// edited\n", encoding="utf-8")
    (repo / "notes.txt").write_text("mine", encoding="utf-8")
    git(repo, "add", "notes.txt")
    plan = plan_commit(repo)
    assert {"compose.yaml", "Dockerfile", ".dockerignore", "envup.yaml", "ENVUP.md"} <= set(plan.files)
    assert ".devcontainer/devcontainer.json" in plan.files
    assert "server.js" not in plan.files and "notes.txt" not in plan.files
    assert not any(f.startswith(".envup/") for f in plan.files)
    commit(repo, plan.files, "env")
    committed = git(repo, "show", "--name-only", "--pretty=format:", "HEAD").split()
    assert sorted(committed) == plan.files
    # What the developer staged or edited stays exactly as it was.
    status = git(repo, "status", "--porcelain")
    assert "A  notes.txt" in status and " M server.js" in status
    assert plan_commit(repo).files == []


def test_commit_command_asks_first(repo):
    refused = invoke("commit", repo)
    assert refused.exit_code == 1 and "compose.yaml" in refused.output and "--yes" in refused.output
    assert git(repo, "log", "--oneline").count("\n") == 1
    done = invoke("commit", repo, "--yes", "-m", "add env", "--json")
    assert json.loads(done.stdout)["commit"]
    nothing = invoke("commit", repo, "--yes", "--json")
    assert json.loads(nothing.stdout)["committed"] == []


def test_unrelated_gitignore_edits_are_not_committed(repo):
    add_ignore_entry(repo, "my-own-folder/")
    plan = plan_commit(repo)
    assert plan.gitignore_left_out and ".gitignore" not in plan.files


def test_commit_refuses_secrets(repo):
    token = "ghp_" + "Z9y8" * 9
    with (repo / "compose.yaml").open("a", encoding="utf-8") as handle:
        handle.write(f"# {token}\n")
    with pytest.raises(EnvUpError) as caught:
        commit(repo, ["compose.yaml"])
    assert caught.value.code == "secret_in_commit" and token not in str(caught.value.params)


def test_tracked_env_file_is_flagged(repo):
    (repo / ".env").write_text("A=1\n", encoding="utf-8")
    git(repo, "add", "-f", ".env")
    plan = plan_commit(repo)
    assert plan.env_tracked and ".env" not in plan.files


def test_commit_outside_a_repository(make_project, monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(EnvUpError) as caught:
        plan_commit(make_project({"a": ""}))
    assert caught.value.code == "not_a_git_repo"


def test_env_ignore_detection(make_project):
    root = make_project({".gitignore": "node_modules\n"})
    assert not env_is_ignored(root)
    add_ignore_entry(root, ".env")
    assert env_is_ignored(root)


# --- process level contract -------------------------------------------------------------


@pytest.mark.parametrize(
    "args, code",
    [([], 0), (["--version"], 0), (["--help"], 0), (["nonsense"], 1), (["scan", "--bad"], 1),
     (["--lang", "fr", "scan"], 1), (["scan", "does-not-exist"], 1)],
)
def test_exit_codes(args, code, capsys):
    with pytest.raises(SystemExit) as caught:
        main(args)
    assert caught.value.code == code


def test_every_command_accepts_the_common_options():
    help_text = runner.invoke(build_app(), ["--help"]).output
    for command in ("init", "scan", "generate", "verify", "up", "down", "doctor", "commit"):
        assert command in help_text
        text = invoke(command, "--help").output
        for option in ("--verbose", "--lang", "--json"):
            assert option in text, (command, option)


def test_module_entry_point_prints_utf8_json(fixture_copy):
    root = fixture_copy("python-script")
    done = subprocess.run(
        [sys.executable, "-m", "envup", "scan", str(root), "--json"], capture_output=True
    )
    assert done.returncode == 0
    assert json.loads(done.stdout.decode("utf-8"))["services"]
