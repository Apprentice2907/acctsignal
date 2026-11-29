"""AcctSignal HTTP API.

GET /                                 dashboard (ranked accounts, alerts, pipeline health)
GET /health                           database reachable + data freshness
GET /identify?ip=...                  which company is behind an IP, and why
GET /diagnose?ip=...&user_agent=...   ticket triage: root cause + suggested fix
GET /audit/{domain}                   self-service domain audit
GET /alerts                           attribution alerts from the latest run
GET /accounts?limit=20                ranked accounts
GET /accounts/{domain}                one account's intent and summary
GET /accounts/{domain}/history        score trend
GET /accounts/{domain}/similar        lookalike accounts
GET /runs?limit=20                    pipeline run log
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse

from acctsignal.db import connect
from acctsignal.resolve import IpResolver
from acctsignal.triage import diagnose_ip, domain_audit

app = FastAPI(title="AcctSignal", version="0.2.0",
              description="B2B account identification, bot filtering and intent scoring.")
_resolver = IpResolver()
_STATIC = Path(__file__).resolve().parent / "static"
STALE_AFTER = timedelta(hours=36)


def get_conn():
    with connect() as conn:
        yield conn


@app.get("/", include_in_schema=False)
def dashboard():
    return FileResponse(_STATIC / "index.html")


@app.get("/health")
def health():
    """Liveness plus freshness: a pipeline that silently stopped is a failure too."""
    try:
        with connect() as conn:
            last = conn.execute(
                "SELECT day, finished_at FROM pipeline_runs "
                "WHERE step = 'score' AND status = 'success' "
                "ORDER BY finished_at DESC LIMIT 1").fetchone()
            failed = conn.execute(
                "SELECT count(*) AS n FROM pipeline_runs "
                "WHERE status = 'failed' AND finished_at > now() - interval '24 hours'"
            ).fetchone()["n"]
    except psycopg.Error as exc:
        raise HTTPException(503, f"database unavailable: {type(exc).__name__}") from exc
    if not last:
        return {"status": "no_data", "last_scored_day": None, "failed_steps_24h": failed}
    age = datetime.now(UTC) - last["finished_at"]
    return {"status": "stale" if age > STALE_AFTER else "ok",
            "last_scored_day": last["day"], "last_run_age_hours": round(age.total_seconds() / 3600, 1),
            "failed_steps_24h": failed}


@app.get("/identify")
def identify(ip: str = Query(..., examples=["198.18.2.40"])):
    r = _resolver.resolve(ip)
    if r.kind == "invalid":
        raise HTTPException(422, r.reason)
    return r.__dict__


@app.get("/diagnose")
def diagnose(ip: str = Query(..., examples=["203.0.113.200"]),
             user_agent: str | None = None, conn=Depends(get_conn)):
    """Answers the usual support ticket ("why isn't this visit showing up?") with a
    root-cause code and a suggested fix."""
    out = diagnose_ip(conn, _resolver, ip, user_agent)
    if out["root_cause"] == "invalid_ip":
        raise HTTPException(422, out["findings"][0])
    return out


@app.get("/audit/{domain}")
def audit(domain: str, conn=Depends(get_conn)):
    """Self-service domain audit: registered ranges, traffic, bot share, top IPs, alerts."""
    out = domain_audit(conn, _resolver, domain)
    if out is None:
        raise HTTPException(404, f"{domain} has no registered ranges and no traffic")
    return out


@app.get("/alerts")
def alerts(conn=Depends(get_conn)):
    return conn.execute(
        "SELECT * FROM attribution_alerts WHERE as_of = (SELECT max(as_of) FROM attribution_alerts) "
        "ORDER BY severity DESC, company_domain").fetchall()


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


@app.get("/accounts/{domain}/history")
def account_history(domain: str, days: int = Query(30, ge=1, le=365), conn=Depends(get_conn)):
    rows = conn.execute(
        "SELECT as_of, intent_score, intent_rank, surge_ratio, recommended_action "
        "FROM account_intent_history WHERE company_domain = %s "
        "ORDER BY as_of DESC LIMIT %s", (domain, days)).fetchall()
    if not rows:
        raise HTTPException(404, f"no history for {domain}")
    return rows[::-1]


@app.get("/accounts/{domain}/similar")
def similar(domain: str, conn=Depends(get_conn)):
    rows = conn.execute(
        """SELECT s.similar_domain, s.cosine, s.rank, a.company_name, a.intent_score,
                  a.recommended_action
           FROM account_similarity s
           LEFT JOIN account_intent a ON a.company_domain = s.similar_domain
           WHERE s.company_domain = %s ORDER BY s.rank""", (domain,)).fetchall()
    if not rows:
        raise HTTPException(404, f"no similarity data for {domain}")
    return rows


@app.get("/runs")
def runs(limit: int = Query(20, ge=1, le=500), conn=Depends(get_conn)):
    return conn.execute(
        "SELECT day, step, status, rows, duration_ms, error, finished_at FROM pipeline_runs "
        "ORDER BY id DESC LIMIT %s", (limit,)).fetchall()
