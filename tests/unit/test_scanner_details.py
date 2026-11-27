import json
import time

import pytest

from envup.errors import EnvUpError
from envup.scanner import sanitize_name, scan
from envup.scanner.files import ProjectFiles
from envup.scanner.java import temurin_version
from envup.scanner.versions import pick_version
from envup.security import is_secret_file


@pytest.mark.parametrize(
    "constraint, candidates, expected",
    [
        (">=18", ["22", "24", "20"], "22"),
        ("^20.1.0", ["22", "20"], "20"),
        ("18.x", ["22", "18"], "18"),
        ("v20.11.1", ["22", "20"], "20"),
        ("^18 || ^20", ["22", "20", "18"], "20"),
        (">= 18 < 21", ["22", "20", "18"], "20"),
        ("18 - 20", ["22", "20"], "20"),
        (">=3.8,<3.12", ["3.12", "3.11"], "3.11"),
        ("~=3.10", ["3.12", "3.10"], "3.12"),
        ("==3.11.*", ["3.12", "3.11"], "3.11"),
        ("!=3.12.*", ["3.12", "3.11"], "3.11"),
        ("~3.9.1", ["3.12", "3.9"], "3.9"),
        (">=4.0", ["3.12"], "4.0"),
        ("lts/*", ["22"], None),
    ],
)
def test_pick_version(constraint, candidates, expected):
    assert pick_version(constraint, candidates) == expected


@pytest.mark.parametrize(
    "raw, expected", [("1.8", "8"), ("17", "17"), ("19", "21"), ("21.0.2", "21"), ("x", None)]
)
def test_temurin_version(raw, expected):
    assert temurin_version(raw) == expected


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        ".env.local",
        ".env.production",
        "prod.env",
        "server.pem",
        "tls.key",
        "id_rsa",
        "id_rsa.pub",
        "id_ed25519",
        "credentials",
        "credentials.json",
        ".netrc",
    ],
)
def test_secret_file_names(name):
    assert is_secret_file(name)


@pytest.mark.parametrize(
    "name", [".env.example", ".env.sample", "env.py", ".env.local.example", "keys.py", "package.json"]
)
def test_ordinary_file_names(name):
    assert not is_secret_file(name)


def test_secret_files_are_never_read(make_project):
    root = make_project(
        {
            ".env": "DB_PASSWORD=topsecret\nONLY_IN_ENV=1\n",
            "server.pem": "PRIVATE",
            "package.json": json.dumps({"dependencies": {"express": "4"}, "scripts": {"start": "node a.js"}}),
            "a.js": "app.listen(3100)\nprocess.env.API_URL\n",
        }
    )
    files = ProjectFiles(root)
    assert files.read(".env") is None
    assert files.read("server.pem") is None
    assert ".env" not in files.files
    profile = scan(root)
    dumped = profile.model_dump_json()
    assert "topsecret" not in dumped and "ONLY_IN_ENV" not in dumped
    assert profile.services[0].env_vars == ["API_URL"]
    assert any(".env" in w for w in profile.warnings)


def test_files_outside_the_project_are_not_read(make_project, tmp_path):
    root = make_project({"main.py": "print()"})
    (tmp_path / "outside.txt").write_text("x")
    assert ProjectFiles(root).read("../outside.txt") is None


def test_dependency_folders_are_ignored(make_project):
    root = make_project(
        {
            "package.json": "{}",
            "node_modules/x/package.json": "{}",
            "dist/app.js": "x",
            "src/com/build/Real.java": "x",
            ".venv/lib.py": "x",
        }
    )
    files = ProjectFiles(root)
    assert files.files == ["package.json", "src/com/build/Real.java"]


def test_utf16_requirements(make_project):
    root = make_project(
        {"requirements.txt": "flask==3.0.0\n".encode("utf-16"), "app.py": "app = Flask(__name__)\n"}
    )
    service = scan(root).services[0]
    assert service.framework == "flask"
    assert service.packages == ["flask==3.0.0"]


def test_included_requirements_and_system_env(make_project):
    root = make_project(
        {
            "requirements.txt": "-r requirements/base.txt\n",
            "requirements/base.txt": "django-environ\nDjango>=5\n",
            "manage.py": "import django\n",
            "proj/settings.py": "X = env('API_TOKEN')\nY = os.getenv('HOME')\n",
        }
    )
    service = scan(root).services[0]
    assert service.framework == "django"
    assert service.env_vars == ["API_TOKEN"]


def test_fastapi_factory_in_src_layout(make_project):
    root = make_project(
        {
            "requirements.txt": "fastapi\nuvicorn\n",
            "src/pkg/__init__.py": "",
            "src/pkg/main.py": "def create_app():\n    return FastAPI()\n",
        }
    )
    start = scan(root).services[0].start_command
    assert start == "uvicorn pkg.main:create_app --host 0.0.0.0 --port 8000 --factory --app-dir src"


def test_port_from_code_updates_command(make_project):
    root = make_project(
        {
            "requirements.txt": "flask\n",
            "server.py": 'app = Flask(__name__)\nif __name__ == "__main__":\n    app.run(port=7001)\n',
        }
    )
    service = scan(root).services[0]
    assert service.ports == [7001]
    assert service.start_command.endswith("--port 7001")


def test_unknown_start_command_has_low_confidence(make_project):
    root = make_project({"requirements.txt": "fastapi\n"})
    service = scan(root).services[0]
    assert "start_command" in service.low_confidence_fields()


@pytest.mark.parametrize(
    "package, scripts, framework, start, stage",
    [
        ({"next": "15"}, {"dev": "next dev"}, "nextjs", "npm run dev", "dev"),
        ({"vite": "6"}, {"dev": "vite --host"}, "vite", "npm run dev", "dev"),
        ({"@nestjs/core": "10"}, {"build": "nest build"}, "nestjs", "node dist/main.js", "runtime"),
        ({"express": "4"}, {"start": "nodemon a.js"}, "express", "npm start", "dev"),
        ({}, {"dev": "tsx a.ts"}, "generic", "npm run dev", "dev"),
    ],
)
def test_node_start_commands(make_project, package, scripts, framework, start, stage):
    root = make_project(
        {"package.json": json.dumps({"dependencies": package, "scripts": scripts})}
    )
    service = scan(root).services[0]
    assert (service.framework, service.start_command, service.stage) == (framework, start, stage)


def test_script_port_flag_and_nvmrc_codename(make_project):
    root = make_project(
        {
            "package.json": json.dumps(
                {"dependencies": {"next": "15"}, "scripts": {"build": "next build", "start": "next start -p 4100"}}
            ),
            ".nvmrc": "lts/iron\n",
        }
    )
    service = scan(root).services[0]
    assert service.ports == [4100]
    assert service.runtime_version.value == "20"


def test_broken_package_json_is_low_confidence(make_project):
    service = scan(make_project({"package.json": "{oops"})).services[0]
    assert "language" in service.low_confidence_fields()


def test_tooling_root_is_dropped_in_monorepo(make_project):
    root = make_project(
        {
            "package.json": json.dumps({"devDependencies": {"prettier": "3"}}),
            "web/package.json": json.dumps({"devDependencies": {"vite": "6"}, "scripts": {"dev": "vite"}}),
            "api/requirements.txt": "flask\n",
            "api/app.py": "app = Flask(__name__)\n",
            "examples/demo/package.json": "{}",
        }
    )
    profile = scan(root)
    assert [s.path for s in profile.services] == ["api", "web"]


def test_maven_multi_module_is_one_service(make_project):
    boot = "<parent><groupId>org.springframework.boot</groupId><version>3.3.5</version></parent>"
    root = make_project(
        {
            "pom.xml": f"<project>{boot}<modules><module>web</module><module>core</module></modules></project>",
            "web/pom.xml": "<project/>",
            "web/src/main/java/App.java": "@SpringBootApplication\nclass App {}\n",
            "core/pom.xml": "<project/>",
        }
    )
    profile = scan(root)
    assert [s.path for s in profile.services] == ["."]
    assert profile.services[0].runtime_version.value == "17"


@pytest.mark.parametrize(
    "build, version",
    [
        ("sourceCompatibility = JavaVersion.VERSION_17\n", "17"),
        ("sourceCompatibility = '1.8'\n", "8"),
        ("kotlin { jvmToolchain(21) }\n", "21"),
    ],
)
def test_gradle_versions(make_project, build, version):
    service = scan(make_project({"build.gradle": build})).services[0]
    assert service.runtime_version.value == version
    assert service.framework == "generic"


def test_java_port_from_properties_and_placeholder(make_project):
    root = make_project(
        {
            "pom.xml": "<project><properties><java.version>${v}</java.version><v>11</v></properties></project>",
            "src/main/resources/application.properties": "server.port=${PORT:9090}\n",
        }
    )
    service = scan(root).services[0]
    assert service.ports == [9090]
    assert service.runtime_version.value == "11"


def test_crlf_and_empty_project_warnings(make_project):
    profile = scan(make_project({"run.sh": b"#!/bin/sh\r\necho\r\n"}))
    assert not profile.services
    assert any("CRLF" in w for w in profile.warnings)
    assert any("没有识别出" in w for w in profile.warnings)


def test_missing_directory(tmp_path):
    with pytest.raises(EnvUpError):
        scan(tmp_path / "nope")


@pytest.mark.parametrize(
    "raw, expected", [("My App!", "my-app"), ("中文目录", "app"), ("_x_", "x"), ("a.b", "a-b")]
)
def test_sanitize_name(raw, expected):
    assert sanitize_name(raw) == expected


def test_scan_is_fast_on_thousands_of_files(make_project):
    files = {f"src/m{i // 100}/f{i}.js": "process.env.A_B\n" for i in range(4500)}
    files["package.json"] = json.dumps({"dependencies": {"express": "4"}, "scripts": {"start": "node x.js"}})
    root = make_project(files)
    durations = []
    # Best of two: antivirus software scanning brand new files distorts the first pass.
    for _ in range(2):
        started = time.perf_counter()
        scan(root)
        durations.append(time.perf_counter() - started)
    assert min(durations) < 3
