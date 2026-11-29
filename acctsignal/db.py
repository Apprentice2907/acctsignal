from __future__ import annotations

from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

from .config import DATABASE_URL, SQL_DIR


@contextmanager
def connect(url: str = DATABASE_URL):
    with psycopg.connect(url, row_factory=dict_row) as conn:
        yield conn


def init_schema(conn) -> None:
    """Create or migrate tables, then commit. DDL takes strong locks (ALTER TABLE takes an
    ACCESS EXCLUSIVE lock even when the column already exists), so holding them in an open
    transaction would block every other connection, including the run logger."""
    conn.execute((SQL_DIR / "schema.sql").read_text(encoding="utf-8"))
    conn.commit()


def sql(name: str) -> str:
    return (SQL_DIR / name).read_text(encoding="utf-8")
