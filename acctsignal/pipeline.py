"""Pipeline steps. Each step works on one day and is idempotent: it deletes that
day's rows before writing, so an Airflow retry or backfill never double-counts.

CLI:
  python -m acctsignal.pipeline backfill --days 28        # seed history, then score
  python -m acctsignal.pipeline run --day 2026-11-29      # one daily run
"""

from __future__ import annotations

import argparse
import logging
from datetime import date, timedelta

from . import bots
from .db import connect, init_schema, sql
from .generate import generate_day, topic_for
from .resolve import IpResolver
from .summarize import Summarizer, rule_based

log = logging.getLogger("acctsignal")


class DataQualityError(RuntimeError):
    pass


def ingest(conn, day: date, anchor: date | None = None) -> int:
    events = generate_day(day, anchor=anchor)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM raw_events WHERE day = %s", (day,))
        cur.executemany(
            "INSERT INTO raw_events (event_id, ts, ip, user_agent, url, session_id) "
            "VALUES (%(event_id)s, %(ts)s, %(ip)s, %(user_agent)s, %(url)s, %(session_id)s)",
            events,
        )
    log.info("ingest %s: %d events", day, len(events))
    return len(events)


def resolve_day(conn, day: date, resolver: IpResolver | None = None) -> dict:
    resolver = resolver or IpResolver()
    raw = conn.execute(
        "SELECT event_id, ts, ip, user_agent, url, session_id FROM raw_events WHERE day = %s",
        (day,),
    ).fetchall()
    bursty = bots.burst_sessions(raw)

    rows, counts = [], {"events": len(raw), "bots": 0, "attributed": 0}
    for e in raw:
        res = resolver.resolve(e["ip"])
        reason = bots.classify(e, res.kind, bursty)
        is_bot = reason is not None
        counts["bots"] += is_bot
        counts["attributed"] += (res.kind == "company" and not is_bot)
        rows.append({
            "event_id": e["event_id"], "ts": e["ts"], "session_id": e["session_id"],
            "url": e["url"], "topic": topic_for(e["url"]),
            "resolution_kind": res.kind, "company_domain": res.company_domain,
            "company_name": res.company_name, "confidence": res.confidence,
            "is_bot": is_bot, "bot_reason": reason,
        })

    with conn.cursor() as cur:
        cur.execute("DELETE FROM resolved_events WHERE day = %s", (day,))
        cur.executemany(
            "INSERT INTO resolved_events (event_id, ts, session_id, url, topic, resolution_kind, "
            "company_domain, company_name, confidence, is_bot, bot_reason) VALUES "
            "(%(event_id)s, %(ts)s, %(session_id)s, %(url)s, %(topic)s, %(resolution_kind)s, "
            "%(company_domain)s, %(company_name)s, %(confidence)s, %(is_bot)s, %(bot_reason)s)",
            rows,
        )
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
    if not 0.02 <= bot_rate <= 0.6:
        problems.append(f"bot rate {bot_rate:.1%} outside 2%-60%")
    if m["bad_reason"]:
        problems.append(f"{m['bad_reason']} rows with inconsistent bot_reason")
    if m["hosting_attributed"]:
        problems.append(f"{m['hosting_attributed']} hosting IPs attributed to a company")
    if problems:
        raise DataQualityError(f"{day}: " + "; ".join(problems))
    m["bot_rate"] = round(bot_rate, 3)
    log.info("quality %s: ok %s", day, m)
    return m


def build_intent(conn, as_of: date, summarizer: Summarizer = rule_based) -> int:
    rows = conn.execute(sql("intent.sql"), {"as_of": as_of}).fetchall()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM account_intent")
        for r in rows:
            s = summarizer(r)
            cur.execute(
                """INSERT INTO account_intent (company_domain, company_name, as_of, visits_7d,
                   visits_28d, sessions_7d, pricing_7d, surge_ratio, intent_score, intent_rank,
                   top_topics, summary, keywords, recommended_action)
                   VALUES (%(company_domain)s, %(company_name)s, %(as_of)s, %(visits_7d)s,
                   %(visits_28d)s, %(sessions_7d)s, %(pricing_7d)s, %(surge_ratio)s,
                   %(intent_score)s, %(intent_rank)s, %(top_topics)s, %(summary)s,
                   %(keywords)s, %(recommended_action)s)""",
                {**r, **s},
            )
    log.info("intent as of %s: %d accounts", as_of, len(rows))
    return len(rows)


def run_day(day: date, anchor: date | None = None, score: bool = True) -> None:
    with connect() as conn:
        init_schema(conn)
        ingest(conn, day, anchor)
        resolve_day(conn, day)
        check_quality(conn, day)
        if score:
            build_intent(conn, day)


def backfill(days: int, end: date) -> None:
    for i in range(days - 1, -1, -1):
        d = end - timedelta(days=i)
        run_day(d, anchor=end, score=(i == 0))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    p = argparse.ArgumentParser(prog="acctsignal.pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--day", type=date.fromisoformat, default=date.today())
    b = sub.add_parser("backfill")
    b.add_argument("--days", type=int, default=28)
    b.add_argument("--end", type=date.fromisoformat, default=date.today())
    a = p.parse_args()
    if a.cmd == "run":
        run_day(a.day)
    else:
        backfill(a.days, a.end)


if __name__ == "__main__":
    main()
