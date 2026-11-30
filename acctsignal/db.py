from __future__ import annotations

from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row, tuple_row

from .config import DATABASE_URL, SQL_DIR

# Bump whenever schema.sql changes. init_schema() runs the DDL only when the database
# is behind this version.
SCHEMA_VERSION = 3


@contextmanager
def connect(url: str = DATABASE_URL):
    with psycopg.connect(url, row_factory=dict_row) as conn:
        yield conn


def _current_version(conn) -> int | None:
    cur = conn.cursor(row_factory=tuple_row)
    if cur.execute("SELECT to_regclass('schema_version')").fetchone()[0] is None:
        return None
    return cur.execute("SELECT max(version) FROM schema_version").fetchone()[0]


def init_schema(conn) -> None:
    """Create or migrate the tables, then commit.

    Runs the DDL only when the schema is out of date. ALTER TABLE takes an ACCESS
    EXCLUSIVE lock even when there is nothing to change, so running it on every pipeline
    step would wait behind any open read (an API request, an analyst's query) and, while
    queued, block every later reader too. When a migration does run, lock_timeout makes
    it fail fast instead of stalling the database.
    """
    version = _current_version(conn)
    conn.commit()                                   # end the read transaction either way
    if version is not None and version >= SCHEMA_VERSION:
        return
    conn.execute("SET LOCAL lock_timeout = '10s'")
    conn.execute((SQL_DIR / "schema.sql").read_text(encoding="utf-8"))
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version ("
                 "version INT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
    conn.execute("INSERT INTO schema_version (version) VALUES (%s) ON CONFLICT DO NOTHING",
                 (SCHEMA_VERSION,))
    conn.commit()


def sql(name: str) -> str:
    return (SQL_DIR / name).read_text(encoding="utf-8")
