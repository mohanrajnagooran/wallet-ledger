"""Tiny migration runner: applies migrations/*.sql in order, once each.
Safe to run from several containers at once (advisory lock)."""
import pathlib
import sys

import psycopg

from . import config

MIGRATIONS_DIR = pathlib.Path(__file__).resolve().parent.parent / "migrations"
LOCK_ID = 727_274_001


def migrate(dsn: str | None = None) -> list[str]:
    applied_now: list[str] = []
    with psycopg.connect(dsn or config.database_url(), autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (LOCK_ID,))
        try:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                       id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                       version text NOT NULL UNIQUE,
                       applied_at timestamptz NOT NULL DEFAULT now())"""
            )
            done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
            for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if path.stem in done:
                    continue
                with conn.transaction():
                    conn.execute(path.read_text())
                    conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (path.stem,))
                applied_now.append(path.stem)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_ID,))
    return applied_now


if __name__ == "__main__":
    done = migrate()
    print("applied:", ", ".join(done) if done else "nothing (up to date)")
    sys.exit(0)
