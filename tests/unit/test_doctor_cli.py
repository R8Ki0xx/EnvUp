import json
import socket

from typer.testing import CliRunner

from envup import doctor
from envup.cli import build_app
from envup.i18n import catalogue, set_lang
from envup.verifier.docker import parse_ps

runner = CliRunner()


class FakeDocker:
    executable = "docker"

    def __init__(self, info=None, compose="2.30.0"):
        self._info, self._compose = info, compose

    def info(self):
        return self._info

    def compose_version(self):
        return self._compose


def statuses(checks):
    return {c.name: c.status for c in checks}


def test_doctor_healthy(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "port_in_use", lambda port: False)
    info = {"ServerVersion": "29.0", "Architecture": "x86_64", "KernelVersion": "microsoft-WSL2"}
    result = statuses(doctor.run_checks(tmp_path, FakeDocker(info)))
    assert result["docker"] == result["compose"] == result["ports"] == "ok"


def test_doctor_daemon_down_old_compose_and_busy_port(tmp_path, monkeypatch):
    (tmp_path / "compose.yaml").write_text(
        "services:\n  db:\n    image: mysql:5.7\n    ports: ['3999:3306']\n", encoding="utf-8"
    )
    monkeypatch.setattr(doctor, "port_in_use", lambda port: port == 3999)
    monkeypatch.setattr(doctor.platform, "machine", lambda: "arm64")
    checks = doctor.run_checks(tmp_path, FakeDocker(None, "2.1.0"))
    result = statuses(checks)
    assert result["docker"] == "fail"
    assert result["compose"] == "warn"
    assert result["ports"] == "warn"
    assert result["platform"] == "warn"


def test_doctor_without_docker(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "port_in_use", lambda port: False)
    fake = FakeDocker()
    fake.executable = None
    assert statuses(doctor.run_checks(tmp_path, fake))["docker"] == "fail"


def test_port_in_use_detects_a_listener():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        assert doctor.port_in_use(server.getsockname()[1])


def test_parse_ps_accepts_both_formats():
    line = '{"Service":"web","State":"running","ExitCode":0}'
    assert parse_ps(f"[{line}]")[0].service == "web"
    assert [c.state for c in parse_ps(f"{line}\n{line}\n")] == ["running", "running"]
    assert parse_ps("") == []


def test_catalogues_have_the_same_keys():
    assert set(catalogue("zh")) == set(catalogue("en"))


def test_help_and_version():
    set_lang("zh")
    result = runner.invoke(build_app(), ["--help"])
    assert result.exit_code == 0 and "scan" in result.output
    assert "envup 0." in runner.invoke(build_app(), ["--version"]).output


def test_scan_json_is_pure_json(make_project):
    root = make_project({"main.py": "print('x')\n"})
    result = runner.invoke(build_app(), ["scan", str(root), "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["services"][0]["language"] == "python"


def test_scan_text_in_both_languages(make_project):
    root = make_project({"main.py": "print('x')\n"})
    zh = runner.invoke(build_app(), ["scan", str(root)])
    en = runner.invoke(build_app(), ["--lang", "en", "scan", str(root)])
    assert "检测到的服务" in zh.output
    assert "Detected services" in en.output


def test_error_has_three_parts_and_no_traceback(tmp_path):
    result = runner.invoke(build_app(), ["scan", str(tmp_path / "missing")])
    assert result.exit_code == 1
    for part in ("发生了什么", "可能的原因", "下一步"):
        assert part in result.output
    assert "Traceback" not in result.output


def test_error_as_json(tmp_path):
    result = runner.invoke(build_app(), ["scan", str(tmp_path / "missing"), "--json"])
    payload = json.loads(result.stdout)
    assert payload["ok"] is False and payload["error"]["code"] == "path_not_found"


def test_unexpected_error_hides_traceback(monkeypatch, tmp_path):
    import envup.cli

    def boom(path):
        raise RuntimeError("boom")

    monkeypatch.setattr(envup.cli, "scan_project", boom)
    quiet = runner.invoke(build_app(), ["scan", str(tmp_path)])
    loud = runner.invoke(build_app(), ["scan", str(tmp_path), "--verbose"])
    assert quiet.exit_code == 1 and "Traceback" not in quiet.output
    assert "Traceback" in loud.output


def test_doctor_exit_code_without_docker(monkeypatch, tmp_path):
    import envup.cli

    monkeypatch.setattr(
        envup.cli, "run_checks", lambda root: [doctor.Check("docker", "fail", "down")]
    )
    result = runner.invoke(build_app(), ["doctor", str(tmp_path), "--json"])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["ok"] is False
