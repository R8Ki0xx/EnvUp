"""Compose definitions of the supported backing services."""

from __future__ import annotations

from dataclasses import dataclass, field

from envup.generator.wiring import DB_NAME, DB_PASSWORD, SERVICE_HOSTS
from envup.images import amd64_only


@dataclass
class Database:
    name: str
    image: str
    volume: str
    data_path: str
    healthcheck: list[str]
    environment: dict[str, str] = field(default_factory=dict)
    platform: str | None = None


def _major(version: str) -> int:
    head = version.split(".")[0].split("-")[0]
    return int(head) if head.isdigit() else 0


def database_for(kind: str, version: str) -> Database:
    name = SERVICE_HOSTS[kind]
    volume = f"{name}-data"
    if kind == "mysql":
        database = Database(
            name,
            f"mysql:{version}",
            volume,
            "/var/lib/mysql",
            [
                "CMD-SHELL",
                'mysqladmin ping -h 127.0.0.1 -uroot -p"$$MYSQL_ROOT_PASSWORD" --silent',
            ],
            {"MYSQL_ROOT_PASSWORD": DB_PASSWORD, "MYSQL_DATABASE": DB_NAME},
        )
    elif kind == "postgresql":
        # Image 18 moved the volume one level up.
        data_path = (
            "/var/lib/postgresql" if _major(version) >= 18 else "/var/lib/postgresql/data"
        )
        database = Database(
            name,
            f"postgres:{version}",
            volume,
            data_path,
            ["CMD-SHELL", f"pg_isready -h 127.0.0.1 -U postgres -d {DB_NAME}"],
            {"POSTGRES_PASSWORD": DB_PASSWORD, "POSTGRES_DB": DB_NAME},
        )
    elif kind == "redis":
        tag = version if "-" in version else f"{version}-alpine"
        database = Database(
            name, f"redis:{tag}", volume, "/data", ["CMD", "redis-cli", "ping"]
        )
    else:
        shell = "mongosh" if _major(version) >= 6 else "mongo"
        database = Database(
            name,
            f"mongo:{version}",
            volume,
            "/data/db",
            ["CMD", shell, "--quiet", "--eval", "db.adminCommand('ping')"],
        )
    if amd64_only(database.image):
        database.platform = "linux/amd64"
    return database
