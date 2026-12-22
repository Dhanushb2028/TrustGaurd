"""Minimal forward-only SQL migration runner.

Plain numbered .sql files are applied in order, each in its own transaction, and
recorded with a checksum. An applied file that later changes on disk is refused:
schema history, like the audit log, is append-only.

Usage:  python -m services.common.migrate
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import psycopg

from services.common.config import get_settings


def apply_migrations(admin_dsn: str, migrations_dir: str | Path) -> list[str]:
    files = sorted(Path(migrations_dir).glob("*.sql"))
    if not files:
        raise FileNotFoundError(f"no migrations found in {migrations_dir}")
    applied_now: list[str] = []
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version TEXT PRIMARY KEY, checksum TEXT NOT NULL,"
            " applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        )
        done = {r[0]: r[1] for r in conn.execute("SELECT version, checksum FROM schema_migrations")}
        for path in files:
            sql = path.read_text()
            checksum = hashlib.sha256(sql.encode()).hexdigest()
            if path.name in done:
                if done[path.name] != checksum:
                    raise RuntimeError(f"migration {path.name} was modified after being applied")
                continue
            with conn.transaction():
                conn.execute(sql)  # no parameters: psycopg sends the file as one simple query
                conn.execute(
                    "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)", (path.name, checksum)
                )
            applied_now.append(path.name)
    return applied_now


def main() -> int:
    settings = get_settings()
    applied = apply_migrations(settings.database_admin_url, settings.migrations_path)
    print(f"migrations applied: {applied if applied else 'none (already up to date)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
