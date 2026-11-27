"""Point an application's connection variables at the generated database containers."""

from __future__ import annotations

# Local development only; override with the same variable in ``.env``.
DB_PASSWORD = "${ENVUP_DB_PASSWORD:-envup}"
DB_NAME = "app"

SERVICE_HOSTS = {"mysql": "mysql", "postgresql": "postgres", "redis": "redis", "mongodb": "mongo"}


def _relational(
    prefixes: tuple[str, ...], host: str, port: str, user: str
) -> dict[str, str]:
    values: dict[str, str] = {}
    for prefix in prefixes:
        for suffix in ("HOST", "HOSTNAME"):
            values[f"{prefix}_{suffix}"] = host
        values[f"{prefix}_PORT"] = port
        for suffix in ("USER", "USERNAME"):
            values[f"{prefix}_{suffix}"] = user
        for suffix in ("PASSWORD", "PASS"):
            values[f"{prefix}_{suffix}"] = DB_PASSWORD
        for suffix in ("NAME", "DATABASE", "DB"):
            values[f"{prefix}_{suffix}"] = DB_NAME
    return values


def _url_scheme(kind: str, language: str, packages: set[str]) -> str:
    if kind == "mysql":
        if language == "python" and "sqlalchemy" in packages:
            for driver in ("pymysql", "aiomysql", "asyncmy"):
                if driver in packages:
                    return f"mysql+{driver}"
        return "mysql"
    if language == "python" and "sqlalchemy" in packages:
        if "asyncpg" in packages:
            return "postgresql+asyncpg"
        if "psycopg" in packages:
            return "postgresql+psycopg"
    return "postgresql"


def _known_variables(kind: str, language: str, packages: set[str]) -> dict[str, str]:
    if kind == "mysql":
        values = _relational(("DB", "MYSQL", "DATABASE"), "mysql", "3306", "root")
        values["MYSQL_ROOT_PASSWORD"] = DB_PASSWORD
        prefix_urls = ("DATABASE_URL", "MYSQL_URL", "MYSQL_URI", "DB_URL")
    elif kind == "postgresql":
        values = _relational(
            ("DB", "POSTGRES", "DATABASE", "POSTGRESQL"), "postgres", "5432", "postgres"
        )
        values.update(
            PGHOST="postgres",
            PGPORT="5432",
            PGUSER="postgres",
            PGPASSWORD=DB_PASSWORD,
            PGDATABASE=DB_NAME,
        )
        prefix_urls = ("DATABASE_URL", "POSTGRES_URL", "POSTGRESQL_URL", "PG_URL", "DB_URL")
    elif kind == "redis":
        url = "redis://redis:6379/0"
        return {
            "REDIS_HOST": "redis",
            "REDIS_PORT": "6379",
            "REDIS_URL": url,
            "REDIS_URI": url,
            "CELERY_BROKER_URL": url,
            "CELERY_RESULT_BACKEND": url,
        }
    else:
        url = f"mongodb://mongo:27017/{DB_NAME}"
        return {
            "MONGO_HOST": "mongo",
            "MONGODB_HOST": "mongo",
            "MONGO_PORT": "27017",
            "MONGODB_PORT": "27017",
            "MONGO_URL": url,
            "MONGO_URI": url,
            "MONGODB_URL": url,
            "MONGODB_URI": url,
            "DATABASE_URL": url,
        }
    user = "root" if kind == "mysql" else "postgres"
    port = 3306 if kind == "mysql" else 5432
    host = SERVICE_HOSTS[kind]
    scheme = _url_scheme(kind, language, packages)
    url = f"{scheme}://{user}:{DB_PASSWORD}@{host}:{port}/{DB_NAME}"
    jdbc = f"jdbc:{kind}://{host}:{port}/{DB_NAME}"
    for name in (*prefix_urls, "JDBC_DATABASE_URL", "JDBC_URL"):
        values[name] = jdbc if language == "java" or name.startswith("JDBC") else url
    return values


def wire_environment(
    language: str,
    framework: str,
    env_names: list[str],
    packages: set[str],
    dependencies: list[str],
) -> dict[str, str]:
    """Environment entries that connect one service to the services it depends on."""
    result: dict[str, str] = {}
    for kind in dependencies:
        known = _known_variables(kind, language, packages)
        for name in env_names:
            if name in known:
                result.setdefault(name, known[name])
        if framework != "spring-boot":
            continue
        if kind in ("mysql", "postgresql"):
            host, port, user = (
                ("mysql", 3306, "root") if kind == "mysql" else ("postgres", 5432, "postgres")
            )
            result.setdefault("SPRING_DATASOURCE_URL", f"jdbc:{kind}://{host}:{port}/{DB_NAME}")
            result.setdefault("SPRING_DATASOURCE_USERNAME", user)
            result.setdefault("SPRING_DATASOURCE_PASSWORD", DB_PASSWORD)
        elif kind == "redis":
            # Spring Boot 3 reads the first name, Boot 2 the second.
            result.setdefault("SPRING_DATA_REDIS_HOST", "redis")
            result.setdefault("SPRING_REDIS_HOST", "redis")
        else:
            result.setdefault("SPRING_DATA_MONGODB_URI", f"mongodb://mongo:27017/{DB_NAME}")
    return result
