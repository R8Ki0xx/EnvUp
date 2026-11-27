"""The verification logic, driven by a fake Docker command line."""

import json
import sys
import time

import pytest
from typer.testing import CliRunner

from envup.cli import build_app
from envup.console import Output
from envup.errors import EnvUpError
from envup.llm.redact import redact
from envup.verifier import health as health_module
from envup.verifier import session as session_module
from envup.verifier.diagnose import diagnose
from envup.verifier.docker import CommandResult, ContainerState, DockerCLI
from envup.verifier.fixer import Repair, key_log_lines, print_result, verify_loop
from envup.verifier.health import ServiceCheck, plan_checks, wait_healthy
from envup.verifier.session import VerifySession

runner = CliRunner()

COMPOSE = """\
name: demo
services:
  web:
    build: {context: .}
    ports: ["8000:8000"]
  db:
    image: postgres:16
    healthcheck: {test: ["CMD", "true"]}
"""


class FakeDocker(DockerCLI):
    """Scripted ``docker``: ``builds`` lists the result of each successive build."""

    def __init__(self, builds=None, up_ok=True, states=None, build_output="ok"):
        super().__init__("docker")
        self.builds = list(builds or [True])
        self.up_ok = up_ok
        self.build_output = build_output
        self.calls: list[list[str]] = []
        self.states = states or [
            ContainerState("web", "running"),
            ContainerState("db", "running", health="healthy"),
        ]

    def require(self):
        return {}

    def run(self, args, *, cwd=None, timeout=60):
        self.calls.append(args)
        if "logs" in args:
            return CommandResult(0, "web-1 | boom password=hunter22")
        return CommandResult(0, "")

    def stream(self, args, *, cwd=None, timeout=600, on_line=None, keep=400):
        self.calls.append(args)
        if "build" in args:
            ok = self.builds.pop(0) if self.builds else True
            text = "ok" if ok else self.build_output
            on_line(text)
            return CommandResult(0 if ok else 1, text)
        return CommandResult(0 if self.up_ok else 1, "up output")

    def containers(self, files, project, cwd):
        return self.states

    def did(self, word):
        return [c for c in self.calls if word in c]


@pytest.fixture
def project(make_project):
    return make_project({"compose.yaml": COMPOSE})


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    monkeypatch.setattr(session_module, "port_in_use", lambda port: False)
    real = health_module.wait_healthy

    def fast(checks, states, timeout, **kwargs):
        kwargs.setdefault("probe", lambda port: 404)
        kwargs.setdefault("sleep", lambda seconds: None)
        return real(checks, states, timeout, **kwargs)

    monkeypatch.setattr(session_module, "wait_healthy", fast)


def make_session(root, docker, **kwargs):
    return VerifySession(root, Output(), docker=docker, **kwargs)


def test_success_builds_starts_checks_and_tears_down(project):
    docker = FakeDocker()
    result = verify_loop(make_session(project, docker))
    assert result.ok and result.urls == {"web": "http://localhost:8000"}
    verbs = [next(w for w in call if w in ("config", "build", "up", "logs", "down")) for call in docker.calls]
    assert verbs == ["config", "build", "up", "logs", "down"]
    assert all("demo-envup-verify" in call for call in docker.calls)
    assert "--volumes" in docker.did("down")[0]
    saved = (result.run_dir / "round-1" / "containers.log").read_text(encoding="utf-8")
    assert "hunter22" not in saved
    assert json.loads((result.run_dir / "summary.json").read_text(encoding="utf-8"))["ok"]


def test_keep_leaves_containers(project):
    docker = FakeDocker()
    result = verify_loop(make_session(project, docker, keep=True))
    assert result.kept and not docker.did("down")


def test_build_failure_reports_stage_and_cleans_up(project, capsys):
    docker = FakeDocker(builds=[False], build_output="ERROR: pg_config executable not found")
    result = verify_loop(make_session(project, docker))
    assert not result.ok and result.cause == "system_library"
    assert result.attempts[0].failure.stage == "build"
    assert docker.did("down") and not docker.did("up")
    print_result(Output(), result, project)
    text = capsys.readouterr().out
    assert "构建镜像" in text and "system_packages" in text and "pg_config" in text


def test_up_failure(project):
    result = verify_loop(make_session(project, FakeDocker(up_ok=False)))
    assert result.attempts[0].failure.stage == "up"


def test_health_failure_when_a_container_exits(project):
    docker = FakeDocker(states=[ContainerState("web", "exited", 1), ContainerState("db", "running", health="healthy")])
    result = verify_loop(make_session(project, docker))
    failure = result.attempts[0].failure
    assert failure.stage == "health" and "退出码 1" in failure.services["web"]
    assert result.cause == "crashed"


def test_repairs_until_success_and_respects_the_limit(project):
    class Repairer:
        calls = 0

        def repair(self, session, attempt):
            self.calls += 1
            return Repair(applied=["Dockerfile"], explanation="why")

    repairer = Repairer()
    result = verify_loop(make_session(project, FakeDocker(builds=[False, False, True])), repairer=repairer)
    assert result.ok and len(result.attempts) == 3 and result.changed_files == ["Dockerfile"]

    stubborn = Repairer()
    docker = FakeDocker(builds=[False] * 10)
    result = verify_loop(make_session(project, docker), repairer=stubborn, max_retries=3)
    assert not result.ok and len(result.attempts) == 4 and stubborn.calls == 3
    assert result.explanation == "why"


def test_repair_that_changes_nothing_stops(project):
    class GiveUp:
        def repair(self, session, attempt):
            return Repair(source_issue=True, explanation="源码有问题", suggestions=["改代码"])

    result = verify_loop(make_session(project, FakeDocker(builds=[False])), repairer=GiveUp())
    assert len(result.attempts) == 1 and result.source_issue and result.suggestions == ["改代码"]


def test_interrupt_still_tears_down(project):
    class Interrupting(FakeDocker):
        def containers(self, *args):
            raise KeyboardInterrupt

    docker = Interrupting()
    with pytest.raises(KeyboardInterrupt):
        verify_loop(make_session(project, docker))
    assert docker.did("down")


def test_busy_ports_are_remapped_for_the_check(project, monkeypatch):
    monkeypatch.setattr(session_module, "port_in_use", lambda port: port == 8000)
    monkeypatch.setattr(session_module, "free_port", lambda: 45123)
    docker = FakeDocker()
    result = verify_loop(make_session(project, docker))
    assert result.urls == {"web": "http://localhost:45123"}
    override = (result.run_dir / "round-1" / "ports.override.yaml").read_text(encoding="utf-8")
    assert "!override" in override and '"45123:8000"' in override
    assert any("ports.override.yaml" in a for a in docker.did("up")[0])


@pytest.mark.parametrize("text", ["services: [", "name: x\n"])
def test_broken_compose_is_a_config_failure(make_project, text):
    root = make_project({"compose.yaml": text})
    docker = FakeDocker()
    result = verify_loop(make_session(root, docker))
    assert result.attempts[0].failure.stage == "config" and not docker.did("down")


def test_missing_compose(make_project):
    with pytest.raises(EnvUpError) as caught:
        make_session(make_project({"a": ""}), FakeDocker())
    assert caught.value.code == "no_compose"


# --- health -----------------------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def run_health(checks, states, probe=lambda port: None, timeout=30):
    clock = Clock()
    return wait_healthy(checks, states, timeout, probe=probe, sleep=clock.sleep, clock=clock), clock


def test_plan_checks():
    plan = plan_checks(
        {
            "services": {
                "a": {"ports": ["127.0.0.1:81:80", {"published": 82}, "53:53/udp"]},
                "b": {},
                "c": {"healthcheck": {}, "ports": []},
                "d": {"healthcheck": {"test": "x"}},
            }
        }
    )
    assert [(c.name, c.kind, c.ports) for c in plan] == [
        ("a", "http", [81, 82]),
        ("b", "stable", []),
        ("c", "stable", []),
        ("d", "healthy", []),
    ]


def test_service_without_port_must_stay_up_15_seconds():
    result, clock = run_health([ServiceCheck("w", "stable")], lambda: [ContainerState("w", "running")])
    assert result.ok and clock.now >= 15


def test_service_without_port_that_exits_fails():
    seen = iter([[ContainerState("w", "running")], [ContainerState("w", "exited", 3)]])
    result, _ = run_health([ServiceCheck("w", "stable")], lambda: next(seen))
    assert result.failures == {"w": ("exited", "3")}


@pytest.mark.parametrize(
    "state, check, reason",
    [
        (ContainerState("s", "running"), ServiceCheck("s", "http", [1]), "no_response"),
        (ContainerState("s", "running", health="starting"), ServiceCheck("s", "healthy"), "unhealthy"),
        (ContainerState("s", "running", health="unhealthy"), ServiceCheck("s", "healthy"), "unhealthy"),
        (ContainerState("s", "created"), ServiceCheck("s", "http", [1]), "missing"),
        (ContainerState("other", "running"), ServiceCheck("s", "stable"), "missing"),
    ],
)
def test_health_failures(state, check, reason):
    result, _ = run_health([check], lambda: [state], timeout=5)
    assert result.failures["s"][0] == reason


def test_crash_after_answering_is_detected():
    calls = {"n": 0}

    def states():
        calls["n"] += 1
        return [ContainerState("s", "running" if calls["n"] == 1 else "exited", 2)]

    result, _ = run_health([ServiceCheck("s", "http", [1])], states, probe=lambda port: 500)
    assert not result.ok


def test_http_probe_ignores_proxy_and_accepts_any_status(monkeypatch):
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    try:
        assert health_module.http_probe(server.server_address[1]) == 404
    finally:
        server.shutdown()
    assert health_module.http_probe(1) is None


# --- docker wrapper -----------------------------------------------------------


def test_stream_collects_output_and_exit_code():
    python = DockerCLI(sys.executable)
    seen = []
    result = python.stream(["-c", "print('a'); print('b'); raise SystemExit(3)"], on_line=seen.append)
    assert (result.returncode, seen, result.ok) == (3, ["a", "b"], False)


def test_stream_times_out_and_kills_the_process():
    started = time.monotonic()
    result = DockerCLI(sys.executable).stream(["-c", "import time; time.sleep(60)"], timeout=1)
    assert result.timed_out and not result.ok and time.monotonic() - started < 30


def test_missing_executables():
    cli = DockerCLI("definitely-not-a-program")
    assert cli.run(["x"]).returncode == -1
    assert cli.capture(["x"]).returncode == -1
    cli.executable = None
    with pytest.raises(EnvUpError) as caught:
        cli.require()
    assert caught.value.exit_code == 2


def test_info_and_require(monkeypatch):
    cli = DockerCLI("docker")
    answers = {"info": CommandResult(0, '{"ServerVersion":"1"}'), "compose": CommandResult(0, "v2.30.0\n")}
    monkeypatch.setattr(cli, "capture", lambda args, **kw: answers[args[0]])
    assert cli.require()["ServerVersion"] == "1" and cli.compose_version() == "2.30.0"
    answers["compose"] = CommandResult(1, "")
    with pytest.raises(EnvUpError) as caught:
        cli.require()
    assert caught.value.code == "compose_missing"
    answers["info"] = CommandResult(0, "not json")
    with pytest.raises(EnvUpError) as caught:
        cli.require()
    assert caught.value.code == "docker_not_running"


@pytest.mark.parametrize(
    "log, stage, reason, cause",
    [
        ("no space left on device", "build", "failed", "disk_full"),
        ("Bind for 0.0.0.0:80 failed: port is already allocated", "up", "failed", "port_busy"),
        ("toomanyrequests: rate", "build", "failed", "registry"),
        ("manifest unknown", "build", "failed", "bad_tag"),
        ("npm warn EBADENGINE", "build", "failed", "runtime_version"),
        ("error TS2304", "build", "failed", "source"),
        ("(could not resolve plugin artifact 'a:b:1')", "build", "failed", "network"),
        ("Error: connect ECONNREFUSED 127.0.0.1", "health", "exited", "database"),
        ("", "build", "timeout", "timeout"),
        ("", "health", "no_response", "no_response"),
        ("", "health", "exited", "crashed"),
        ("", "build", "failed", "unknown"),
    ],
)
def test_diagnose(log, stage, reason, cause):
    assert diagnose(log, stage, reason) == cause


def test_key_log_lines_keep_early_errors():
    log = "\n".join(["ERROR first"] + [f"line {i}" for i in range(100)])
    lines = key_log_lines(log)
    assert lines[0] == "ERROR first" and lines[-1] == "line 99" and len(lines) == 31


def test_redact_keeps_references():
    text = 'MYSQL_ROOT_PASSWORD: "${ENVUP_DB_PASSWORD:-envup}"'
    assert redact(text) == text


def test_verify_command_without_docker(project, monkeypatch):
    monkeypatch.setattr(DockerCLI, "require", lambda self: (_ for _ in ()).throw(EnvUpError("docker_not_running", exit_code=2, detail="")))
    result = runner.invoke(build_app(), ["verify", str(project)])
    assert result.exit_code == 2 and "Docker 没有在运行" in result.output


def test_verify_command_exit_codes_and_json(project, monkeypatch):
    docker = FakeDocker(builds=[False, True])
    import envup.cli

    monkeypatch.setattr(
        envup.cli, "VerifySession", lambda root, out, **kw: VerifySession(root, out, docker=docker, **kw)
    )
    failed = runner.invoke(build_app(), ["verify", str(project), "--no-fix", "--json"])
    assert failed.exit_code == 3
    assert json.loads(failed.stdout)["failure"]["stage"] == "build"
    passed = runner.invoke(build_app(), ["verify", str(project), "--no-fix", "--json"])
    assert passed.exit_code == 0 and json.loads(passed.stdout)["ok"]
