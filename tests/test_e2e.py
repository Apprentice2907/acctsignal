"""End-to-end against a real Postgres. Skipped unless DATABASE_URL is set
(CI sets it; locally: docker compose up -d postgres)."""

import json
import os
from datetime import date
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL")

END = date(2026, 11, 29)
IN_MARKET = {"contoso-health.example", "litware.example", "woodgrove.example",
             "blueyonder.example"}
TICKETS = [json.loads(line) for line in
           (Path(__file__).resolve().parent.parent / "evals" / "tickets.jsonl")
           .read_text(encoding="utf-8").splitlines() if line.strip()]
TABLES = ("account_intent, account_intent_history, attribution_alerts, account_similarity, "
          "pipeline_runs, resolved_events, raw_events")


@pytest.fixture(scope="module")
def conn():
    from acctsignal.db import connect, init_schema
    from acctsignal.pipeline import backfill

    with connect() as c:
        c.execute(f"DROP TABLE IF EXISTS {TABLES} CASCADE")
        init_schema(c)
    backfill(28, END)
    with connect() as c:
        yield c


@pytest.fixture(scope="module")
def client(conn):
    from fastapi.testclient import TestClient

    from api.main import app

    return TestClient(app)


def test_in_market_accounts_rank_on_top(conn):
    top = conn.execute(
        "SELECT company_domain FROM account_intent ORDER BY intent_rank, company_domain LIMIT 4"
    ).fetchall()
    assert {r["company_domain"] for r in top} == IN_MARKET


def test_only_real_buyers_go_to_sales(conn):
    # Precision and recall of 100% on the default dataset: v1 also sent 3 noise accounts.
    sent = conn.execute(
        "SELECT company_domain FROM account_intent WHERE recommended_action = 'sales_outreach'"
    ).fetchall()
    assert {r["company_domain"] for r in sent} == IN_MARKET


def test_sql_score_matches_python(conn):
    from acctsignal.scoring import intent_score

    for r in conn.execute("SELECT * FROM account_intent").fetchall():
        assert r["intent_score"] == intent_score(r["surge_ratio"], r["pricing_7d"],
                                                 r["sessions_7d"], r["visits_7d"])


def test_scraper_inside_company_block_is_filtered(conn):
    # Coho's block hosts a burst scraper every day; it must not inflate Coho's intent.
    row = conn.execute(
        "SELECT count(*) FILTER (WHERE bot_reason = 'burst_rate') AS burst "
        "FROM resolved_events WHERE company_domain = 'coho.example'"
    ).fetchone()
    assert row["burst"] >= 28 * 60
    coho = conn.execute(
        "SELECT intent_score FROM account_intent WHERE company_domain = 'coho.example'"
    ).fetchone()
    assert coho["intent_score"] < 50


def test_uptime_monitor_does_not_inflate_pricing(conn):
    row = conn.execute(
        "SELECT count(*) AS n FROM resolved_events "
        "WHERE company_domain = 'margies.example' AND bot_reason = 'machine_cadence'"
    ).fetchone()
    assert row["n"] == 28 * 288
    m = conn.execute(
        "SELECT pricing_7d, intent_score FROM account_intent WHERE company_domain = 'margies.example'"
    ).fetchone()
    assert m["pricing_7d"] < 20 and m["intent_score"] < 50


def test_shared_proxy_is_flagged_and_quarantined(conn):
    alerts = conn.execute(
        "SELECT company_domain, alert, evidence FROM attribution_alerts WHERE as_of = %s", (END,)
    ).fetchall()
    by = {(a["company_domain"], a["alert"]): a for a in alerts}
    assert by[("tailspin.example", "single_ip_dominance")]["evidence"]["ip"] == "198.18.4.77"
    assert ("coho.example", "high_bot_share") in by
    assert ("margies.example", "high_bot_share") in by
    # No alert on real buyers: an alert that fires everywhere gets ignored.
    assert not {d for d, _ in by} & IN_MARKET
    t = conn.execute(
        "SELECT recommended_action FROM account_intent WHERE company_domain = 'tailspin.example'"
    ).fetchone()
    assert t["recommended_action"] == "verify_attribution"


def test_lookalikes_find_the_other_buyers(conn):
    for domain in IN_MARKET:
        rows = conn.execute(
            "SELECT similar_domain FROM account_similarity WHERE company_domain = %s AND rank <= 3",
            (domain,)).fetchall()
        assert {r["similar_domain"] for r in rows} == IN_MARKET - {domain}


def test_history_and_run_log(conn):
    h = conn.execute(
        "SELECT count(*) AS n FROM account_intent_history WHERE company_domain = 'contoso-health.example'"
    ).fetchone()
    assert h["n"] == 7
    steps = conn.execute(
        "SELECT step, count(*) AS n FROM pipeline_runs WHERE status = 'success' GROUP BY step"
    ).fetchall()
    assert {r["step"]: r["n"] for r in steps} == {
        "ingest": 28, "resolve": 28, "quality_gate": 28,
        "attribution_audit": 7, "score": 7, "similarity": 7}


def test_failed_step_is_logged(conn):
    from acctsignal.pipeline import DataQualityError, check_quality, tracked

    empty = date(2001, 1, 1)
    with pytest.raises(DataQualityError):
        with tracked(empty, "quality_gate"):
            check_quality(conn, empty)
    row = conn.execute(
        "SELECT status, error FROM pipeline_runs WHERE day = %s ORDER BY id DESC LIMIT 1", (empty,)
    ).fetchone()
    assert row["status"] == "failed" and "no raw events" in row["error"]
    conn.execute("DELETE FROM pipeline_runs WHERE day = %s", (empty,))
    conn.commit()


def test_rerun_is_idempotent(conn):
    from acctsignal.pipeline import run_day

    q = ("SELECT (SELECT count(*) FROM raw_events) AS raw, "
         "(SELECT count(*) FROM attribution_alerts) AS alerts, "
         "(SELECT count(*) FROM account_intent_history) AS hist")
    before = conn.execute(q).fetchone()
    run_day(END, anchor=END)
    assert conn.execute(q).fetchone() == before


@pytest.mark.parametrize("ticket", TICKETS, ids=[t["id"] for t in TICKETS])
def test_ticket_triage(conn, ticket):
    from acctsignal.resolve import IpResolver
    from acctsignal.triage import diagnose_ip

    out = diagnose_ip(conn, IpResolver(), ticket["ip"], ticket.get("user_agent"))
    assert out["root_cause"] == ticket["expected_root_cause"], out["findings"]


def test_api(client):
    assert client.get("/identify", params={"ip": "198.18.8.9"}).json()["company_domain"] == "woodgrove.example"
    assert client.get("/identify", params={"ip": "nope"}).status_code == 422
    assert client.get("/accounts/woodgrove.example").json()["recommended_action"] == "sales_outreach"
    assert client.get("/accounts/nope.example").status_code == 404
    d = client.get("/diagnose", params={"ip": "203.0.113.10"}).json()
    assert d["root_cause"] == "vpn_or_hosting" and d["counted_for_intent"] is False
    assert client.get("/health").json()["status"] == "ok"


def test_api_audit_alerts_similar_history(client):
    a = client.get("/audit/tailspin.example").json()
    assert a["ranges"][0]["cidr"] == "198.18.4.0/24"
    assert a["top_ips"][0]["ip"] == "198.18.4.77"
    assert any("198.18.4.77" in v for v in a["verdict"])
    assert client.get("/audit/contoso-health.example").json()["verdict"] == ["attribution looks healthy"]
    assert client.get("/audit/nope.example").status_code == 404
    assert {x["alert"] for x in client.get("/alerts").json()} == {"single_ip_dominance", "high_bot_share"}
    sim = client.get("/accounts/litware.example/similar").json()
    assert sim[0]["similar_domain"] in IN_MARKET
    hist = client.get("/accounts/litware.example/history").json()
    assert len(hist) == 7 and hist[-1]["as_of"] == END.isoformat()
    assert client.get("/runs", params={"limit": 3}).status_code == 200
    page = client.get("/")
    assert page.status_code == 200 and "AcctSignal" in page.text


def test_run_log_is_not_blocked_by_schema_init(conn):
    # Regression: the DAG called init_schema() and then logged the step on a second
    # connection. The uncommitted DDL locks blocked the log insert forever (a deadlock
    # across two connections, which Postgres cannot detect). init_schema now commits.
    from acctsignal.db import connect, init_schema
    from acctsignal.pipeline import tracked

    probe = date(2001, 1, 2)
    with connect() as c:
        init_schema(c)
        with tracked(probe, "probe"):
            pass
    row = conn.execute("SELECT status FROM pipeline_runs WHERE day = %s", (probe,)).fetchone()
    assert row and row["status"] == "success"
    conn.execute("DELETE FROM pipeline_runs WHERE day = %s", (probe,))
    conn.commit()


def test_live_events_identify_now_and_dedupe(client, conn):
    batch = [
        {"event_id": "live-1", "ip": "198.18.2.40", "url": "/pricing", "session_id": "live-s",
         "user_agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/131.0 Safari/537.36",
         "ts": "2026-11-29T12:00:00Z"},
        {"event_id": "live-2", "ip": "203.0.113.200", "url": "/docs/api", "session_id": "live-v",
         "user_agent": "Mozilla/5.0 (Macintosh) Safari/605.1.15", "ts": "2026-11-29T12:00:05Z"},
        {"event_id": "live-3", "ip": "198.18.5.9", "url": "/pricing", "session_id": "live-b",
         "user_agent": "python-requests/2.32.3", "ts": "2026-11-29T12:00:06Z"},
    ]
    out = {r["event_id"]: r for r in client.post("/events", json=batch).json()}
    assert out["live-1"]["company_domain"] == "contoso-health.example" and not out["live-1"]["is_bot"]
    assert out["live-2"]["resolution_kind"] == "hosting" and out["live-2"]["bot_reason"] == "datacenter_ip"
    assert out["live-3"]["bot_reason"] == "ua_signature"
    assert not any(r["duplicate"] for r in out.values())

    again = client.post("/events", json=batch[:1]).json()
    assert again[0]["duplicate"] is True
    n = conn.execute("SELECT count(*) AS n FROM resolved_events WHERE event_id LIKE 'live-%'").fetchone()
    assert n["n"] == 3

    assert client.post("/events", json=[{"ip": "999.1.1.1", "url": "/", "session_id": "x"}]).status_code == 422
    # The nightly batch is the source of truth: re-running the day replaces live rows.
    from acctsignal.pipeline import run_day
    run_day(END, anchor=END)
    n = conn.execute("SELECT count(*) AS n FROM raw_events WHERE event_id LIKE 'live-%'").fetchone()
    assert n["n"] == 0
