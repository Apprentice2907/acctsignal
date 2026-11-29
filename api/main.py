"""AcctSignal HTTP API.

GET /health
GET /identify?ip=...                 which company is behind an IP, and why
GET /diagnose?ip=...&user_agent=...  self-service triage: resolution + bot verdict + history
GET /accounts?limit=20               ranked in-market accounts
GET /accounts/{domain}               one account's intent and summary
"""

from __future__ import annotations

from fastapi import Depends, FastAPI, HTTPException, Query

from acctsignal import bots
from acctsignal.db import connect
from acctsignal.resolve import IpResolver

app = FastAPI(title="AcctSignal", version="0.1.0")
_resolver = IpResolver()


def get_conn():
    with connect() as conn:
        yield conn


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/identify")
def identify(ip: str = Query(..., examples=["198.18.2.40"])):
    r = _resolver.resolve(ip)
    if r.kind == "invalid":
        raise HTTPException(422, r.reason)
    return r.__dict__


@app.get("/diagnose")
def diagnose(ip: str, user_agent: str | None = None, conn=Depends(get_conn)):
    """Answers the usual support ticket ("why isn't this visit showing up?")
    without an engineer digging through logs."""
    r = _resolver.resolve(ip)
    if r.kind == "invalid":
        raise HTTPException(422, r.reason)

    findings = [r.reason]
    if user_agent is not None and bots.ua_reason(user_agent):
        findings.append("user agent looks automated; events are filtered as bot traffic")

    seen = conn.execute(
        """SELECT count(*) AS events,
                  count(*) FILTER (WHERE e.is_bot) AS bot_events,
                  array_remove(array_agg(DISTINCT e.bot_reason), NULL) AS bot_reasons,
                  max(e.ts) AS last_seen
           FROM raw_events r JOIN resolved_events e USING (event_id)
           WHERE r.ip = %s""",
        (ip,),
    ).fetchone()
    if seen["events"] == 0:
        findings.append("no events from this IP in the warehouse")
    elif seen["bot_events"] == seen["events"]:
        findings.append(f"all events filtered as bots ({', '.join(seen['bot_reasons'])})")

    return {"resolution": r.__dict__, "history": seen, "findings": findings,
            "counted_for_intent": r.kind == "company" and seen["events"] > seen["bot_events"]}


@app.get("/accounts")
def accounts(limit: int = Query(20, ge=1, le=200), conn=Depends(get_conn)):
    return conn.execute(
        "SELECT * FROM account_intent ORDER BY intent_rank, company_domain LIMIT %s", (limit,)
    ).fetchall()


@app.get("/accounts/{domain}")
def account(domain: str, conn=Depends(get_conn)):
    row = conn.execute(
        "SELECT * FROM account_intent WHERE company_domain = %s", (domain,)
    ).fetchone()
    if not row:
        raise HTTPException(404, f"no intent data for {domain}")
    return row
