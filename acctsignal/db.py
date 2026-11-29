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
    conn.execute((SQL_DIR / "schema.sql").read_text(encoding="utf-8"))


def sql(name: str) -> str:
    return (SQL_DIR / name).read_text(encoding="utf-8")
