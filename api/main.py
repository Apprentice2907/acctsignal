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
POST /events                          real-time ingestion: store events, identify visitors now
"""

from __future__ import annotations

import ipaddress
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

from acctsignal.db import connect, init_schema
from acctsignal.live import ingest_live
from acctsignal.resolve import IpResolver
from acctsignal.triage import diagnose_ip, domain_audit

log = logging.getLogger("acctsignal.api")
_resolver = IpResolver()
_STATIC = Path(__file__).resolve().parent / "static"
STALE_AFTER = timedelta(hours=36)
LIVE_MAX_AGE = timedelta(days=30)      # older events fall outside every scoring window
LIVE_MAX_SKEW = timedelta(minutes=5)   # tolerated client clock drift into the future


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Create or migrate the schema on startup, so a fresh database answers with empty
    # results instead of errors. If the database is down, start anyway and report 503s.
    try:
        with connect() as conn:
            init_schema(conn)
    except psycopg.Error as exc:
        log.warning("schema init skipped, database unavailable: %s", exc)
    yield


app = FastAPI(title="AcctSignal", version="0.3.1", lifespan=lifespan,
              description="B2B account identification, bot filtering and intent scoring.")


@app.exception_handler(psycopg.OperationalError)
async def db_unavailable(_request: Request, exc: psycopg.OperationalError):
    return JSONResponse(status_code=503, content={"detail": "database unavailable, retry shortly"})


@app.exception_handler(psycopg.errors.UndefinedTable)
async def db_not_initialised(_request: Request, exc: psycopg.errors.UndefinedTable):
    return JSONResponse(status_code=503,
                        content={"detail": "database not initialised; restart the API or run the backfill"})


def _domain(domain: str) -> str:
    """Domains are case-insensitive and may carry a trailing dot."""
    return domain.strip().lower().rstrip(".")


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
    except psycopg.errors.UndefinedTable:
        return {"status": "no_data", "last_scored_day": None, "failed_steps_24h": 0}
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
    domain = _domain(domain)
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
    domain = _domain(domain)
    row = conn.execute(
        "SELECT * FROM account_intent WHERE company_domain = %s", (domain,)
    ).fetchone()
    if not row:
        raise HTTPException(404, f"no intent data for {domain}")
    return row


@app.get("/accounts/{domain}/history")
def account_history(domain: str, days: int = Query(30, ge=1, le=365), conn=Depends(get_conn)):
    domain = _domain(domain)
    rows = conn.execute(
        "SELECT as_of, intent_score, intent_rank, surge_ratio, recommended_action "
        "FROM account_intent_history WHERE company_domain = %s "
        "ORDER BY as_of DESC LIMIT %s", (domain, days)).fetchall()
    if not rows:
        raise HTTPException(404, f"no history for {domain}")
    return rows[::-1]


@app.get("/accounts/{domain}/similar")
def similar(domain: str, conn=Depends(get_conn)):
    domain = _domain(domain)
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


class Event(BaseModel):
    event_id: str = Field(default_factory=lambda: uuid.uuid4().hex, min_length=1, max_length=64)
    ts: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None),
                         description="UTC; naive timestamps are read as UTC")
    ip: str = Field(examples=["198.18.2.40"])
    user_agent: str | None = Field(None, max_length=1024)
    url: str = Field(min_length=1, max_length=2048, examples=["/pricing"])
    session_id: str = Field(min_length=1, max_length=64, examples=["s-123"])

    @field_validator("ip")
    @classmethod
    def valid_ip(cls, v: str) -> str:
        return str(ipaddress.ip_address(v.strip()))      # raises -> 422 with a clear message

    @field_validator("ts")
    @classmethod
    def utc_in_window(cls, v: datetime) -> datetime:
        # The warehouse stores UTC without a zone; convert aware timestamps.
        v = v.astimezone(UTC).replace(tzinfo=None) if v.tzinfo else v
        now = datetime.now(UTC).replace(tzinfo=None)
        if v > now + LIVE_MAX_SKEW:
            raise ValueError("timestamp is in the future")
        if v < now - LIVE_MAX_AGE:
            raise ValueError(f"timestamp is older than {LIVE_MAX_AGE.days} days; backfill it instead")
        return v


@app.post("/events")
def post_events(events: list[Event] = Body(...), conn=Depends(get_conn)):
    """Store up to 1,000 events and return who each visitor is, right away. Re-sending
    an event_id is a no-op (`duplicate: true`), so retries are safe. Session-level bot
    rules run in the nightly batch, which re-resolves these events with the whole day."""
    if len(events) > 1000:
        raise HTTPException(413, "at most 1000 events per request")
    return ingest_live(conn, [e.model_dump() for e in events], _resolver)
