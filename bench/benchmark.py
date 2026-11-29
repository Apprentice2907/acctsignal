"""Throughput benchmark: how fast does one day of traffic move through the pipeline?

  python bench/benchmark.py --scale 100

Runs in a scratch schema so it never touches real data. Reports events/second for
resolver lookups, ingest (COPY) and resolve + bot filter (COPY), at the chosen scale.
"""

from __future__ import annotations

import argparse
import random
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

from acctsignal.config import DATABASE_URL  # noqa: E402
from acctsignal.db import init_schema  # noqa: E402
from acctsignal.generate import generate_day  # noqa: E402
from acctsignal.pipeline import ingest, resolve_day  # noqa: E402
from acctsignal.resolve import IpResolver  # noqa: E402

SCHEMA = "bench"
DAY = date(2026, 11, 29)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--scale", type=int, default=100)
    p.add_argument("--database-url", default=DATABASE_URL)
    a = p.parse_args()

    r = IpResolver()
    rng = random.Random(1)
    ips = [f"198.18.{rng.randrange(1, 25)}.{rng.randrange(256)}" for _ in range(200_000)]
    t = time.perf_counter()
    for ip in ips:
        r.resolve(ip)
    lookups = len(ips) / (time.perf_counter() - t)

    t = time.perf_counter()
    n = len(generate_day(DAY, scale=a.scale))
    gen_s = time.perf_counter() - t

    with psycopg.connect(a.database_url, autocommit=True) as c:
        c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        c.execute(f"CREATE SCHEMA {SCHEMA}")
    sep = "&" if "?" in a.database_url else "?"
    url = f"{a.database_url}{sep}options=-csearch_path%3D{SCHEMA}"
    try:
        with psycopg.connect(url, row_factory=dict_row) as conn:
            init_schema(conn)
            t = time.perf_counter()
            ingest(conn, DAY, scale=a.scale)
            conn.commit()
            ingest_s = time.perf_counter() - t - gen_s     # ingest() regenerates the day
            t = time.perf_counter()
            resolve_day(conn, DAY, r)
            conn.commit()
            resolve_s = time.perf_counter() - t
    finally:
        with psycopg.connect(a.database_url, autocommit=True) as c:
            c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")

    print(f"scale {a.scale}: {n:,} events in one day")
    print(f"  resolver lookups    {lookups:>12,.0f} /s  (pure Python, binary search)")
    print(f"  ingest (COPY)       {n / max(ingest_s, 1e-9):>12,.0f} events/s")
    print(f"  resolve + bots      {n / resolve_s:>12,.0f} events/s  (read, classify, COPY back)")


if __name__ == "__main__":
    main()
