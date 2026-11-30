"""Pipeline steps. Each step works on one day and is idempotent: it deletes that
day's rows before writing, so an Airflow retry or backfill never double-counts.

  ingest -> resolve (+ bot filter) -> quality gate -> attribution audit -> score -> similarity

Every step is recorded in `pipeline_runs` (status, row count, duration, error), on its
own connection so a failed step is still logged after its transaction rolls back.

CLI:
  python -m acctsignal.pipeline backfill --days 28        # seed history and score each day
  python -m acctsignal.pipeline run --day 2026-11-29      # one daily run
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from contextlib import contextmanager
from datetime import date, timedelta

import psycopg
from psycopg.types.json import Jsonb

from . import bots
from .config import DATABASE_URL
from .db import connect, init_schema, sql
from .generate import generate_day, topic_for
from .resolve import IpResolver
from .summarize import Summarizer, rule_based

log = logging.getLogger("acctsignal")

RAW_COLS = ("event_id", "ts", "ip", "user_agent", "url", "session_id")
RESOLVED_COLS = ("event_id", "ts", "session_id", "url", "topic", "resolution_kind",
                 "company_domain", "company_name", "confidence", "is_bot", "bot_reason")


class DataQualityError(RuntimeError):
    pass


@contextmanager
def tracked(day: date, step: str, url: str = DATABASE_URL):
    """Record a step in pipeline_runs. Yields a dict; set ["rows"] / ["details"]."""
    info: dict = {"rows": None, "details": None}
    t0 = time.perf_counter()
    status, error = "success", None
    try:
        yield info
    except Exception as exc:
        status, error = "failed", f"{type(exc).__name__}: {exc}"
        raise
    finally:
        try:
            with psycopg.connect(url, autocommit=True) as c:
                # Logging must never hang the pipeline: give up instead of waiting on a lock.
                c.execute("SET lock_timeout = '5s'")
                c.execute(
                    "INSERT INTO pipeline_runs (day, step, status, rows, duration_ms, error, details) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (day, step, status, info["rows"], int((time.perf_counter() - t0) * 1000),
                     error, json.dumps(info["details"], default=str) if info["details"] else None),
                )
        except psycopg.Error as log_exc:          # never mask the step's own error
            log.warning("could not record run for %s/%s: %s", day, step, log_exc)


def ingest(conn, day: date, anchor: date | None = None, seed: int = 7, scale: int = 1) -> int:
    events = generate_day(day, anchor=anchor, seed=seed, scale=scale)
    with conn.cursor() as cur:
        # Replace only this loader's rows. Events that arrived live via POST /events stay,
        # and resolve_day() re-resolves them with the full-day session rules.
        cur.execute("DELETE FROM raw_events WHERE day = %s AND source = 'batch'", (day,))
        with cur.copy(f"COPY raw_events ({', '.join(RAW_COLS)}) FROM STDIN") as cp:
            for e in events:
                cp.write_row(tuple(e[c] for c in RAW_COLS))
    log.info("ingest %s: %d events", day, len(events))
    return len(events)


def resolve_day(conn, day: date, resolver: IpResolver | None = None) -> dict:
    resolver = resolver or IpResolver()
    raw = conn.execute(
        f"SELECT {', '.join(RAW_COLS)} FROM raw_events WHERE day = %s", (day,)
    ).fetchall()
    bursty = bots.burst_sessions(raw)
    cadenced = bots.cadence_sessions(raw)
    cache: dict = {}                     # one lookup per distinct IP, not per event

    counts = {"events": len(raw), "bots": 0, "attributed": 0}
    with conn.cursor() as cur:
        cur.execute("DELETE FROM resolved_events WHERE day = %s", (day,))
        with cur.copy(f"COPY resolved_events ({', '.join(RESOLVED_COLS)}) FROM STDIN") as cp:
            for e in raw:
                res = cache.get(e["ip"]) or cache.setdefault(e["ip"], resolver.resolve(e["ip"]))
                reason = bots.classify(e, res.kind, bursty, cadenced)
                is_bot = reason is not None
                counts["bots"] += is_bot
                counts["attributed"] += (res.kind == "company" and not is_bot)
                cp.write_row((e["event_id"], e["ts"], e["session_id"], e["url"], topic_for(e["url"]),
                              res.kind, res.company_domain, res.company_name, res.confidence,
                              is_bot, reason))
    log.info("resolve %s: %s", day, counts)
    return counts


def check_quality(conn, day: date) -> dict:
    """Fail the run loudly instead of publishing bad scores."""
    m = conn.execute(
        """
        SELECT
          (SELECT count(*) FROM raw_events WHERE day = %(d)s)                         AS raw,
          (SELECT count(*) FROM resolved_events WHERE day = %(d)s)                    AS resolved,
          (SELECT count(*) FROM resolved_events WHERE day = %(d)s AND is_bot)         AS bots,
          (SELECT count(*) FROM resolved_events WHERE day = %(d)s
             AND (is_bot) <> (bot_reason IS NOT NULL))                                AS bad_reason,
          (SELECT count(*) FROM resolved_events WHERE day = %(d)s
             AND resolution_kind = 'hosting' AND company_domain IS NOT NULL)          AS hosting_attributed
        """,
        {"d": day},
    ).fetchone()

    problems = []
    if m["raw"] == 0:
        problems.append("no raw events")
    if m["resolved"] != m["raw"]:
        problems.append(f"{m['raw'] - m['resolved']} raw events were not resolved")
    bot_rate = m["bots"] / m["raw"] if m["raw"] else 0
    if not 0.02 <= bot_rate <= 0.8:
        problems.append(f"bot rate {bot_rate:.1%} outside 2%-80%")
    if m["bad_reason"]:
        problems.append(f"{m['bad_reason']} rows with inconsistent bot_reason")
    if m["hosting_attributed"]:
        problems.append(f"{m['hosting_attributed']} hosting IPs attributed to a company")
    if problems:
        raise DataQualityError(f"{day}: " + "; ".join(problems))
    m["bot_rate"] = round(bot_rate, 3)
    log.info("quality %s: ok %s", day, m)
    return m


def audit_attribution(conn, as_of: date) -> int:
    """Flag accounts whose numbers are probably wrong before a customer notices:
    one IP carrying most of an account's human traffic (a shared proxy or a bad range),
    or most of an account's traffic being filtered as bots."""
    rows = conn.execute(sql("attribution_audit.sql"), {"as_of": as_of}).fetchall()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM attribution_alerts WHERE as_of = %s", (as_of,))
        cur.executemany(
            "INSERT INTO attribution_alerts (as_of, company_domain, company_name, alert, "
            "severity, evidence, detail) VALUES (%(as_of)s, %(company_domain)s, %(company_name)s, "
            "%(alert)s, %(severity)s, %(evidence)s, %(detail)s)",
            [{**r, "as_of": as_of, "evidence": Jsonb(r["evidence"])} for r in rows],
        )
    log.info("attribution audit %s: %d alerts", as_of, len(rows))
    return len(rows)


def build_intent(conn, as_of: date, summarizer: Summarizer = rule_based) -> int:
    rows = conn.execute(sql("intent.sql"), {"as_of": as_of}).fetchall()
    alerts: dict[str, list[str]] = {}
    for a in conn.execute("SELECT company_domain, alert FROM attribution_alerts WHERE as_of = %s",
                          (as_of,)).fetchall():
        alerts.setdefault(a["company_domain"], []).append(a["alert"])

    with conn.cursor() as cur:
        cur.execute("DELETE FROM account_intent")
        cur.execute("DELETE FROM account_intent_history WHERE as_of = %s", (as_of,))
        for r in rows:
            r["alerts"] = sorted(alerts.get(r["company_domain"], []))
            s = summarizer(r)
            params = {**r, **s}
            cur.execute(
                """INSERT INTO account_intent (company_domain, company_name, as_of, visits_7d,
                   visits_28d, sessions_7d, pricing_7d, surge_ratio, intent_score, intent_rank,
                   top_topics, alerts, summary, keywords, recommended_action)
                   VALUES (%(company_domain)s, %(company_name)s, %(as_of)s, %(visits_7d)s,
                   %(visits_28d)s, %(sessions_7d)s, %(pricing_7d)s, %(surge_ratio)s,
                   %(intent_score)s, %(intent_rank)s, %(top_topics)s, %(alerts)s, %(summary)s,
                   %(keywords)s, %(recommended_action)s)""",
                params,
            )
            cur.execute(
                """INSERT INTO account_intent_history (as_of, company_domain, intent_score,
                   intent_rank, surge_ratio, recommended_action)
                   VALUES (%(as_of)s, %(company_domain)s, %(intent_score)s, %(intent_rank)s,
                   %(surge_ratio)s, %(recommended_action)s)""",
                params,
            )
    log.info("intent as of %s: %d accounts", as_of, len(rows))
    return len(rows)


def build_similarity(conn, as_of: date) -> int:
    """Lookalike accounts: cosine similarity of each account's 28-day topic mix."""
    rows = conn.execute(sql("similarity.sql"), {"as_of": as_of}).fetchall()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM account_similarity")
        cur.executemany(
            "INSERT INTO account_similarity (company_domain, similar_domain, cosine, rank) "
            "VALUES (%(company_domain)s, %(similar_domain)s, %(cosine)s, %(rank)s)",
            rows,
        )
    log.info("similarity as of %s: %d pairs", as_of, len(rows))
    return len(rows)


def run_day(day: date, anchor: date | None = None, score: bool = True,
            seed: int = 7, scale: int = 1, url: str = DATABASE_URL) -> None:
    with connect(url) as conn:
        init_schema(conn)
        steps = [
            ("ingest", lambda: ingest(conn, day, anchor, seed, scale)),
            ("resolve", lambda: resolve_day(conn, day)),
            ("quality_gate", lambda: check_quality(conn, day)),
        ]
        if score:
            steps += [
                ("attribution_audit", lambda: audit_attribution(conn, day)),
                ("score", lambda: build_intent(conn, day)),
                ("similarity", lambda: build_similarity(conn, day)),
            ]
        for name, fn in steps:
            with tracked(day, name, url) as info:
                out = fn()
                info["rows"] = out if isinstance(out, int) else out.get("events", out.get("raw"))
                info["details"] = out if isinstance(out, dict) else None
            conn.commit()


def backfill(days: int, end: date, seed: int = 7, url: str = DATABASE_URL) -> None:
    for i in range(days - 1, -1, -1):
        d = end - timedelta(days=i)
        # Score every day once a 7-day window exists, so account_intent_history has a trend.
        run_day(d, anchor=end, score=(i < 7), seed=seed, url=url)


def _days(value: str) -> int:
    n = int(value)
    if not 1 <= n <= 365:
        raise argparse.ArgumentTypeError("must be between 1 and 365")
    return n


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    p = argparse.ArgumentParser(prog="acctsignal.pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--day", type=date.fromisoformat, default=date.today())
    b = sub.add_parser("backfill")
    b.add_argument("--days", type=_days, default=28)
    b.add_argument("--end", type=date.fromisoformat, default=date.today())
    a = p.parse_args(argv)
    if a.cmd == "run":
        run_day(a.day)
    else:
        backfill(a.days, a.end)


if __name__ == "__main__":
    main()
