"""Real-time ingestion (speed layer).

POST /events stores each event and identifies the visitor immediately, so a page can
personalise for "a visitor from Contoso" while they are still on it. Only per-event
rules can run here (user agent, datacenter IP). The session-level rules (burst rate,
machine cadence) need the whole day, so the nightly batch re-resolves the day and its
answer replaces this one. The batch is the source of truth; this is the fast first guess.

Idempotent: re-sending an event_id is a no-op, so clients can retry safely.
"""

from __future__ import annotations

from . import bots
from .generate import topic_for
from .resolve import IpResolver


def ingest_live(conn, events: list[dict], resolver: IpResolver) -> list[dict]:
    if not events:
        return []
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO raw_events (event_id, ts, ip, user_agent, url, session_id) "
            "VALUES (%(event_id)s, %(ts)s, %(ip)s, %(user_agent)s, %(url)s, %(session_id)s) "
            "ON CONFLICT (event_id) DO NOTHING RETURNING event_id",
            events, returning=True,
        )
        new: set[str] = set()
        while True:
            row = cur.fetchone()
            if row:
                new.add(row["event_id"])
            if not cur.nextset():
                break

        out, rows = [], []
        for e in events:
            r = resolver.resolve(e["ip"])
            reason = bots.ua_reason(e.get("user_agent")) or (
                "datacenter_ip" if r.kind == "hosting" else None)
            out.append({"event_id": e["event_id"], "duplicate": e["event_id"] not in new,
                        "resolution_kind": r.kind, "company_name": r.company_name,
                        "company_domain": r.company_domain, "confidence": r.confidence,
                        "is_bot": reason is not None, "bot_reason": reason})
            if e["event_id"] in new:
                rows.append({**e, "topic": topic_for(e["url"]), "resolution_kind": r.kind,
                             "company_domain": r.company_domain, "company_name": r.company_name,
                             "confidence": r.confidence, "is_bot": reason is not None,
                             "bot_reason": reason})
        if rows:
            cur.executemany(
                "INSERT INTO resolved_events (event_id, ts, session_id, url, topic, resolution_kind, "
                "company_domain, company_name, confidence, is_bot, bot_reason) VALUES "
                "(%(event_id)s, %(ts)s, %(session_id)s, %(url)s, %(topic)s, %(resolution_kind)s, "
                "%(company_domain)s, %(company_name)s, %(confidence)s, %(is_bot)s, %(bot_reason)s) "
                "ON CONFLICT (event_id) DO NOTHING",
                rows,
            )
    conn.commit()
    return out
