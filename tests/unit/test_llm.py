"""Redaction, configuration, providers, JSON handling and the safety policy."""

import json

import httpx
import pytest
from pydantic import BaseModel

from envup.console import Output
from envup.errors import EnvUpError
from envup.generator import generate
from envup.llm.assist import Assistant
from envup.llm.client import LLMClient, estimate_tokens, extract_json
from envup.llm.config import LLMConfig, config_path, load_config
from envup.llm.provider import Completion, LLMProvider, create_provider
from envup.llm.redact import MASK, redact
from envup.policy import (
    check_compose_policy,
    check_dockerfile_policy,
    check_dockerignore_policy,
    check_spec_policy,
    with_header,
)
from envup.scanner import scan

# Assembled at run time so that no scanner mistakes the test data for real keys.
OPENAI_KEY = "sk-" + "proj-Ab12Cd34Ef56Gh78Ij90"
ANTHROPIC_KEY = "sk-" + "ant-api03-Ab12Cd34Ef56Gh78"
GITHUB_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
FINE_GRAINED = "github_pat_" + "11ABCDEFG0abcdefghij_klmnop"
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
JWT = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTYifQ" + ".dozjgNryP4J3jVmNHl0w5N"
PRIVATE_KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----"


@pytest.mark.parametrize(
    "secret",
    [OPENAI_KEY, ANTHROPIC_KEY, GITHUB_TOKEN, FINE_GRAINED, AWS_KEY, JWT, PRIVATE_KEY],
    ids=["openai", "anthropic", "ghp", "github_pat", "akia", "jwt", "private_key"],
)
@pytest.mark.parametrize("wrapper", ["{}", "error: token {} rejected", '{{"v":"{}"}}', "?k={}&x=1"])
def test_known_secret_formats_are_redacted(secret, wrapper):
    result = redact(wrapper.format(secret))
    assert secret not in result and MASK in result


@pytest.mark.parametrize(
    "url",
    [
        "postgres://admin:S3cr3tPw@db:5432/app",
        "mysql+pymysql://root:p%40ss@localhost/x",
        "redis://:onlypassword@redis:6379/0",
        "mongodb+srv://u:hunter2@cluster0.example.net/db",
        "amqp://guest:pa:ss@mq",
        "git+https://user:tok3n@github.com/a/b.git",
        "https://0123456789abcdef0123@github.com/a/b.git",
    ],
)
def test_password_urls_are_redacted(url):
    result = redact(f"connecting to {url} now")
    assert MASK in result
    for part in ("S3cr3tPw", "p%40ss", "onlypassword", "hunter2", "pa:ss", "tok3n", "0123456789abcdef0123"):
        assert part not in result


@pytest.mark.parametrize(
    "text, secret",
    [
        ("DB_PASSWORD=abc123xyz", "abc123xyz"),
        ('"apiKey": "zzz999zzz"', "zzz999zzz"),
        ("client_secret: 'qqq111qqq'", "qqq111qqq"),
        ("spring.datasource.password=rootpw99", "rootpw99"),
        ("Authorization: Bearer abcdefgh12345678", "abcdefgh12345678"),
    ],
)
def test_assignments_are_redacted(text, secret):
    assert secret not in redact(text)


@pytest.mark.parametrize(
    "text",
    [
        "npm install express@4.21.0",
        "DB_PASSWORD=",
        "MYSQL_ROOT_PASSWORD: ${ENVUP_DB_PASSWORD:-envup}",
        "https://registry.npmjs.org/@types/node",
        "task-runner sk-ip finished",
        "mysql://root:${ENVUP_DB_PASSWORD:-envup}@mysql:3306/app",
    ],
)
def test_ordinary_text_is_untouched(text):
    assert redact(text) == text


# --- configuration ---------------------------------------------------------------


def test_no_key_means_no_llm():
    assert load_config() is None


@pytest.mark.parametrize(
    "env, provider, base, model",
    [
        ({"ENVUP_MODEL": "gpt-x"}, "openai", "https://api.openai.com/v1", "gpt-x"),
        ({"ENVUP_MODEL": "claude-opus-5-5"}, "anthropic", "https://api.anthropic.com", "claude-opus-5-5"),
        ({"ENVUP_PROVIDER": "anthropic"}, "anthropic", "https://api.anthropic.com", "claude-opus-5-5"),
        ({"ENVUP_BASE_URL": "https://relay.example/v1/", "ENVUP_MODEL": "claude-x"}, "openai",
         "https://relay.example/v1", "claude-x"),
        ({"ENVUP_BASE_URL": "http://localhost:8080/v1", "ENVUP_MODEL": "m"}, "openai",
         "http://localhost:8080/v1", "m"),
    ],
)
def test_config_from_environment(monkeypatch, env, provider, base, model):
    monkeypatch.setenv("ENVUP_API_KEY", "k")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    config = load_config()
    assert (config.provider, config.base_url, config.model) == (provider, base, model)
    assert "api_key" not in repr(config)


def test_config_file_and_environment_priority(monkeypatch):
    config_path().write_text('[llm]\napi_key="file"\nmodel="from-file"\n', encoding="utf-8")
    assert load_config().model == "from-file"
    monkeypatch.setenv("ENVUP_MODEL", "from-env")
    assert load_config().model == "from-env"


@pytest.mark.parametrize(
    "env, code",
    [
        ({}, "llm_model_missing"),
        ({"ENVUP_PROVIDER": "other"}, "llm_bad_provider"),
        ({"ENVUP_BASE_URL": "http://relay.example/v1", "ENVUP_MODEL": "m"}, "llm_insecure_url"),
    ],
)
def test_config_errors(monkeypatch, env, code):
    monkeypatch.setenv("ENVUP_API_KEY", "k")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(EnvUpError) as caught:
        load_config()
    assert caught.value.code == code


def test_unreadable_config_file():
    config_path().write_text("a = [", encoding="utf-8")
    with pytest.raises(EnvUpError) as caught:
        load_config()
    assert caught.value.code == "llm_config_unreadable"


# --- providers ---------------------------------------------------------------------


def provider_for(kind, handler, base="https://relay.example/v1", model="m"):
    config = LLMConfig(kind, "key-123456", base, model)
    return create_provider(config, transport=httpx.MockTransport(handler), sleep=lambda s: None)


def openai_ok(text="{}", finish="stop"):
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": text}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        },
    )


def test_openai_request_and_response():
    seen = []

    def handler(request):
        seen.append(request)
        return openai_ok('{"a":1}')

    result = provider_for("openai", handler).complete("sys", "usr")
    assert (result.text, result.input_tokens, result.output_tokens) == ('{"a":1}', 11, 7)
    assert str(seen[0].url) == "https://relay.example/v1/chat/completions"
    assert seen[0].headers["Authorization"] == "Bearer key-123456"
    body = json.loads(seen[0].content)
    assert body["messages"][0] == {"role": "system", "content": "sys"}


def test_openai_relay_without_json_mode():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if "response_format" in bodies[-1]:
            return httpx.Response(400, text="unknown field response_format")
        return openai_ok()

    provider_for("openai", handler).complete("s", "u")
    assert len(bodies) == 2 and "response_format" not in bodies[1]


def anthropic_ok(stop="end_turn"):
    return httpx.Response(
        200,
        json={
            "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": '{"a":1}'}],
            "stop_reason": stop,
            "usage": {"input_tokens": 5, "cache_read_input_tokens": 3, "output_tokens": 2},
        },
    )


def test_anthropic_request_and_response():
    seen = []

    def handler(request):
        seen.append(request)
        return anthropic_ok()

    official = provider_for("anthropic", handler, "https://api.anthropic.com", "claude-opus-5-5")
    result = official.complete("sys", "usr")
    assert (result.text, result.input_tokens, result.output_tokens) == ('{"a":1}', 8, 2)
    request = seen[0]
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["x-api-key"] == "key-123456"
    assert request.headers["anthropic-version"] == "2026-10-21"
    body = json.loads(request.content)
    assert body["system"] == "sys" and body["fallbacks"] == "default"
    assert not {"temperature", "top_p", "top_k", "thinking"} & set(body)

    relay = provider_for("anthropic", handler, "https://relay.example/v1", "claude-opus-5-5")
    relay.complete("s", "u")
    assert str(seen[1].url) == "https://relay.example/v1/messages"
    assert "fallbacks" not in json.loads(seen[1].content)


@pytest.mark.parametrize(
    "kind, response, code",
    [
        ("anthropic", lambda: anthropic_ok("refusal"), "llm_refused"),
        ("anthropic", lambda: anthropic_ok("max_tokens"), "llm_truncated"),
        ("openai", lambda: openai_ok(finish="length"), "llm_truncated"),
        ("openai", lambda: httpx.Response(200, json={}), "llm_bad_response"),
        ("openai", lambda: httpx.Response(200, text="<html>"), "llm_bad_response"),
        ("openai", lambda: httpx.Response(401, text="bad key key-123456"), "llm_auth"),
        ("openai", lambda: httpx.Response(404), "llm_not_found"),
        ("openai", lambda: httpx.Response(422), "llm_rejected"),
        ("openai", lambda: httpx.Response(503), "llm_unavailable"),
    ],
)
def test_provider_errors(kind, response, code):
    with pytest.raises(EnvUpError) as caught:
        provider_for(kind, lambda request: response()).complete("s", "u")
    assert caught.value.code == code
    assert "key-123456" not in str(caught.value.params)


def test_retries_rate_limits_and_network_errors():
    outcomes = ["network", 429, "ok"]

    def handler(request):
        outcome = outcomes.pop(0)
        if outcome == "network":
            raise httpx.ConnectError("no route")
        return openai_ok() if outcome == "ok" else httpx.Response(outcome)

    assert provider_for("openai", handler).complete("s", "u").text == "{}"

    def down(request):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(EnvUpError) as caught:
        provider_for("openai", down).complete("s", "u")
    assert caught.value.code == "llm_unavailable"


# --- client -----------------------------------------------------------------------


class Scripted(LLMProvider):
    def __init__(self, *replies, usage=(0, 0)):
        super().__init__(LLMConfig("openai", "k", "https://x", "scripted"))
        self.replies = list(replies)
        self.prompts: list[tuple[str, str]] = []
        self.usage_pair = usage

    def request(self, system, user):
        raise NotImplementedError

    def parse(self, data):
        raise NotImplementedError

    def complete(self, system, user):
        self.prompts.append((system, user))
        reply = self.replies.pop(0)
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return Completion(text, *self.usage_pair)


class Answer(BaseModel):
    value: int


@pytest.mark.parametrize(
    "text", ['{"value": 1}', '```json\n{"value": 1}\n```', 'Sure! {"value": 1} Done.']
)
def test_extract_json(text):
    assert extract_json(text) == {"value": 1}


def test_invalid_reply_is_retried_once_with_the_reason(tmp_path):
    provider = Scripted("nonsense", {"value": 2}, usage=(10, 3))
    client = LLMClient(provider)
    assert client.ask("s", f"log {GITHUB_TOKEN}", Answer, log_dir=tmp_path).value == 2
    assert client.usage() == {"requests": 2, "input_tokens": 20, "output_tokens": 6, "estimated": False}
    assert "could not be used" in provider.prompts[1][1]
    # Redacted on the wire and in the stored logs.
    assert GITHUB_TOKEN not in provider.prompts[0][1]
    logs = "".join(p.read_text(encoding="utf-8") for p in tmp_path.iterdir())
    assert GITHUB_TOKEN not in logs and "llm-request-1.json" in [p.name for p in tmp_path.iterdir()]


def test_two_invalid_replies_fail():
    client = LLMClient(Scripted({"value": "x"}, "{}"))
    with pytest.raises(EnvUpError) as caught:
        client.ask("s", "u", Answer)
    assert caught.value.code == "llm_invalid_json"
    assert client.estimated and client.input_tokens > 0


def test_estimate_tokens():
    assert estimate_tokens("abcdefgh") == 3
    assert estimate_tokens("中文内容") == 5


# --- policy -----------------------------------------------------------------------

GOOD_DOCKERFILE = """# Generated by envup v0.1.0
FROM node:22-bookworm-slim AS base
RUN chown node:node /srv
FROM base AS dev
USER node
FROM base AS runtime
COPY --from=dev /x /x
USER node
CMD ["node", "a.js"]
"""


def test_good_dockerfile_passes():
    assert check_dockerfile_policy(GOOD_DOCKERFILE) == []


@pytest.mark.parametrize(
    "old, new, problem",
    [
        ("node:22-bookworm-slim", "node:latest", "base image"),
        ("node:22-bookworm-slim", "node", "base image"),
        ("node:22-bookworm-slim", "evil/node:22", "base image"),
        ("USER node\nCMD", "USER root\nCMD", "runs as root"),
        ("AS dev\nUSER node", "AS dev", "runs as root"),
        ("AS runtime", "AS final", "missing"),
        ("COPY --from=dev /x /x", "COPY --from=evil/img:1 /x /x", "--from"),
        ("COPY --from=dev /x /x", "COPY .env /x", "copies_secret_file"),
        ("RUN chown node:node /srv", "RUN --security=insecure id", "RUN flag"),
        ("RUN chown node:node /srv", "RUN --mount=type=ssh id", "RUN flag"),
        ("RUN chown node:node /srv", "ENV API_TOKEN=abc123abc", "secret_in_env"),
        ("# Generated by envup v0.1.0", "# syntax=evil/frontend:1", "parser directives"),
    ],
)
def test_dockerfile_policy(old, new, problem):
    problems = check_dockerfile_policy(GOOD_DOCKERFILE.replace(old, new))
    assert any(problem in item for item in problems), problems


def test_dockerfile_without_from():
    assert "no FROM instruction" in check_dockerfile_policy("RUN true\n")


GOOD_COMPOSE = """name: p
services:
  web:
    build: {context: "./web"}
    env_file: [{path: .env, required: false}]
    environment: {A: "${ENVUP_X:-1}", B: "${KEPT}"}
    volumes: ["data:/data"]
volumes:
  data:
"""


def test_good_compose_passes():
    assert check_compose_policy(GOOD_COMPOSE, GOOD_COMPOSE) == []


@pytest.mark.parametrize(
    "old, new, problem",
    [
        ("    volumes:", "    privileged: true\n    volumes:", "privileged"),
        ("    volumes:", "    network_mode: host\n    volumes:", "network_mode"),
        ("    volumes:", "    cap_add: [SYS_ADMIN]\n    volumes:", "cap_add"),
        ("    volumes:", "    extends: {file: ../x.yml}\n    volumes:", "extends"),
        ('["data:/data"]', '["/:/host"]', "named volumes"),
        ('["data:/data"]', '["/var/run/docker.sock:/var/run/docker.sock"]', "named volumes"),
        ('["data:/data"]', '[{type: bind, source: /etc, target: /e}]', "named volumes"),
        ("  data:\n", "  data: {driver_opts: {o: bind, device: /}}\n", "options"),
        ('"./web"', '"../.."', "leaves the project"),
        ('"./web"', '"https://evil.example/repo.git"', "leaves the project"),
        ('context: "./web"', 'context: ".", ssh: [default]', "ssh"),
        ("path: .env", "path: /root/.env", "env_file"),
        ("path: .env", "path: ../.aws/credentials", "env_file"),
        ('A: "${ENVUP_X:-1}"', 'A: "${AWS_SECRET_ACCESS_KEY}"', "host variable"),
        ('A: "${ENVUP_X:-1}"', 'A: "$HOME"', "host variable"),
        ('A: "${ENVUP_X:-1}"', "GITHUB_TOKEN: null", "passes through"),
        ('A: "${ENVUP_X:-1}"', 'API_KEY: "literal-value-1"', "secret"),
        ("name: p", "name: other", "project name"),
        ("name: p", "name: p\ninclude: [x.yml]", "include"),
        ("    volumes:", "    user: root\n    volumes:", "root"),
    ],
)
def test_compose_policy(old, new, problem):
    changed = GOOD_COMPOSE.replace(old, new)
    assert changed != GOOD_COMPOSE
    problems = check_compose_policy(changed, GOOD_COMPOSE)
    assert any(problem in item for item in problems), problems


def test_compose_policy_list_environment_and_images():
    text = "services:\n  a:\n    image: evil/db:1\n    environment: [HOME, 'X=1']\n"
    problems = check_compose_policy(text)
    assert any("image" in p for p in problems) and any("HOME" in p for p in problems)
    assert check_compose_policy("[")[0].startswith("invalid YAML")
    assert check_compose_policy("a: 1") == ["compose file has no services"]


def test_dockerignore_policy():
    good = "**/.env\n**/.env.*\n!**/.env.example\n**/*.pem\n**/*.key\n"
    assert check_dockerignore_policy(good, good) == []
    assert check_dockerignore_policy(good.replace("**/*.pem\n", ""), good)
    assert check_dockerignore_policy(good + "!.env\n", good)


def test_spec_policy():
    base = "version: 1\nservices:\n  a: {language: python, runtime: '3.12', path: .}\n"
    assert check_spec_policy(base.replace("3.12", "3.11"), base) == []
    assert check_spec_policy(base.replace("path: .", "path: sub"), base)
    assert check_spec_policy(base.replace("path: .", "path: .., x: 1"), base)
    assert check_spec_policy(base.replace("path: .", "environment: {A: '${HOME}'}"), base)


def test_with_header():
    assert with_header("FROM x\r\n").startswith("# Generated by envup v")
    assert with_header(GOOD_DOCKERFILE) == GOOD_DOCKERFILE


# --- assistance during generation ------------------------------------------------


def assistant(*replies):
    provider = Scripted(*replies)
    return Assistant(LLMClient(provider), Output()), provider


def test_low_confidence_fields_are_completed(make_project):
    root = make_project({"requirements.txt": "fastapi\nuvicorn\n", "web/handlers.py": "SOURCE_MARKER = 1\n"})
    helper, provider = assistant(
        {"services": [{"name": "proj", "runtime_version": "3.11", "framework": "django",
                       "start_command": "uvicorn web.handlers:app --host 0.0.0.0 --port 8000"}]}
    )
    profile = helper.complete_profile(root, scan(root))
    service = profile.services[0]
    assert service.runtime_version.value == "3.11"
    assert service.start_command.startswith("uvicorn web.handlers")
    # Confident fields stay as the scanner found them.
    assert service.framework == "fastapi"
    sent = provider.prompts[0][1]
    assert "fastapi" in sent and "web/handlers.py" in sent and "SOURCE_MARKER" not in sent


def test_completion_rejects_bad_values_and_survives_errors(make_project):
    root = make_project({"requirements.txt": "fastapi\n"})
    helper, _ = assistant(
        {"services": [{"name": "proj", "runtime_version": "latest", "start_command": "a\nb"}]}
    )
    before = scan(root)
    assert helper.complete_profile(root, before) == before
    broken, _ = assistant("x", "y")
    assert broken.complete_profile(root, before) == before


def test_confident_profile_costs_nothing(fixture_copy):
    root = fixture_copy("node-nextjs")
    helper, provider = assistant()
    helper.complete_profile(root, scan(root))
    assert not provider.prompts


def test_unknown_stack_is_discovered_and_gets_a_dockerfile(make_project):
    root = make_project({"go.mod": "module demo\n", "main.go": "package main\n"})
    dockerfile = (
        "FROM golang:1.23 AS runtime\nWORKDIR /app\nCOPY . .\nUSER nobody\nCMD [\"go\", \"run\", \".\"]\n"
    )
    helper, _ = assistant(
        {"services": [
            {"name": "demo", "language": "go", "runtime_version": "1.23",
             "start_command": "go run .", "ports": [8080]},
            {"name": "bad", "path": "../x", "language": "go", "runtime_version": "1",
             "start_command": "x"},
        ]},
        {"dockerfile": "FROM golang:latest\n"},
        {"dockerfile": dockerfile},
    )
    result = generate(root, completer=helper.complete_profile, fallback=helper.dockerfile_fallback(root))
    assert list(result.spec.services) == ["demo"]
    assert (root / "Dockerfile").read_text(encoding="utf-8").startswith("# Generated by envup")


def test_unsafe_fallback_dockerfile_is_refused(make_project):
    root = make_project({"envup.yaml": "version: 1\nservices:\n  a: {language: go, runtime: '1.23', start: x}\n"})
    helper, _ = assistant({"dockerfile": "FROM golang:latest\n"}, {"dockerfile": "FROM golang:latest\n"})
    with pytest.raises(EnvUpError) as caught:
        generate(root, fallback=helper.dockerfile_fallback(root))
    assert caught.value.code == "llm_unsafe_dockerfile"
