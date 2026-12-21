#!/usr/bin/env python3
"""Dump production Postgres and restore it into the local gyma_django database."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
DUMP_PATH = ROOT / "data" / "dumps" / "pure_fitness.dump"
LOCAL_HOSTS = {"localhost", "127.0.0.1"}
LOCAL_DB_NAME = "gyma_django"
PG_BIN_CANDIDATES = [
    Path("/opt/homebrew/opt/postgresql@18/bin"),
    Path("/opt/homebrew/opt/postgresql@17/bin"),
    Path("/opt/homebrew/opt/postgresql@16/bin"),
    Path("/usr/local/opt/postgresql@18/bin"),
]


def load_env() -> None:
    env_path = ROOT / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def parse_db_url(url: str, label: str):
    parsed = urlparse(url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise SystemExit(f"{label} must be a postgres URL.")
    name = unquote((parsed.path or "").lstrip("/").split("?")[0])
    if not name:
        raise SystemExit(f"{label} is missing a database name.")
    return parsed, name


def require_local_target(url: str):
    parsed, name = parse_db_url(url, "DATABASE_URL")
    host = (parsed.hostname or "").lower()
    if host not in LOCAL_HOSTS:
        raise SystemExit("DATABASE_URL must point at localhost or 127.0.0.1.")
    if name != LOCAL_DB_NAME:
        raise SystemExit(f"DATABASE_URL database name must be {LOCAL_DB_NAME}.")
    return parsed


def require_safe_source(prod_url: str, local_url: str) -> None:
    if not prod_url:
        raise SystemExit("Set PROD_DATABASE_URL to the production dump source.")
    if prod_url == local_url:
        raise SystemExit("PROD_DATABASE_URL must not equal DATABASE_URL.")
    parse_db_url(prod_url, "PROD_DATABASE_URL")


def require_not_prod_app() -> None:
    if os.environ.get("APP_ENV", "local").strip().lower() == "prod":
        raise SystemExit("Refusing to dump or restore while APP_ENV=prod.")


def pg_bin(name: str) -> str:
    for directory in PG_BIN_CANDIDATES:
        candidate = directory / name
        if candidate.is_file():
            return str(candidate)
    found = shutil.which(name)
    if not found:
        raise SystemExit(f"{name} is not installed.")
    return found


def pg_env(parsed, dbname: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PGHOST"] = parsed.hostname or "localhost"
    env["PGPORT"] = str(parsed.port or 5432)
    if parsed.username:
        env["PGUSER"] = unquote(parsed.username)
    if parsed.password:
        env["PGPASSWORD"] = unquote(parsed.password)
    env["PGDATABASE"] = dbname or unquote((parsed.path or "").lstrip("/").split("?")[0])
    query = parse_qs(parsed.query)
    if query.get("sslmode"):
        env["PGSSLMODE"] = query["sslmode"][0]
    return env


def run(cmd: list[str], env: dict[str, str] | None = None) -> None:
    try:
        subprocess.run(cmd, check=True, env=env)
    except subprocess.CalledProcessError as exc:
        tool = Path(cmd[0]).name
        raise SystemExit(f"{tool} failed with exit code {exc.returncode}.") from None


def dump() -> None:
    load_env()
    require_not_prod_app()
    local_url = os.environ.get("DATABASE_URL", "")
    prod_url = os.environ.get("PROD_DATABASE_URL", "")
    require_local_target(local_url)
    require_safe_source(prod_url, local_url)
    parsed, dbname = parse_db_url(prod_url, "PROD_DATABASE_URL")
    DUMP_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = DUMP_PATH.with_suffix(".dump.tmp")
    if tmp_path.exists():
        tmp_path.unlink()
    print(f"Dumping production database to {DUMP_PATH.relative_to(ROOT)}")
    run(
        [
            pg_bin("pg_dump"),
            "--format=custom",
            "--no-owner",
            "--no-acl",
            f"--file={tmp_path}",
        ],
        env=pg_env(parsed, dbname),
    )
    tmp_path.replace(DUMP_PATH)
    print("Dump complete.")


def restore() -> None:
    load_env()
    require_not_prod_app()
    local_url = os.environ.get("DATABASE_URL", "")
    parsed = require_local_target(local_url)
    if not DUMP_PATH.is_file():
        raise SystemExit(f"Missing dump file {DUMP_PATH.relative_to(ROOT)}. Run make dump-prod first.")
    env = pg_env(parsed, "postgres")
    print(f"Recreating local database {LOCAL_DB_NAME}")
    run(
        [
            pg_bin("psql"),
            "-d",
            "postgres",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            (
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = '{LOCAL_DB_NAME}' AND pid <> pg_backend_pid();"
            ),
        ],
        env=env,
    )
    run([pg_bin("dropdb"), "--if-exists", LOCAL_DB_NAME], env=pg_env(parsed, "postgres"))
    run([pg_bin("createdb"), LOCAL_DB_NAME], env=pg_env(parsed, "postgres"))
    print(f"Restoring {DUMP_PATH.relative_to(ROOT)}")
    run(
        [
            pg_bin("pg_restore"),
            "--no-owner",
            "--no-acl",
            "--exit-on-error",
            "--dbname",
            LOCAL_DB_NAME,
            str(DUMP_PATH),
        ],
        env=pg_env(parsed, LOCAL_DB_NAME),
    )
    print("Restore complete.")


def main(argv: list[str]) -> None:
    if len(argv) != 2 or argv[1] not in {"dump", "restore"}:
        raise SystemExit("Usage: python scripts/mirror_db.py dump|restore")
    if argv[1] == "dump":
        dump()
    else:
        restore()


if __name__ == "__main__":
    main(sys.argv)
