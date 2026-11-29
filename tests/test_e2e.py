"""End-to-end against a real Postgres. Skipped unless DATABASE_URL is set
(CI sets it; locally: docker compose up -d postgres)."""

import os
from datetime import date

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL")

END = date(2026, 11, 29)


@pytest.fixture(scope="module")
def conn():
    from acctsignal.db import connect, init_schema
    from acctsignal.pipeline import backfill

    with connect() as c:
        c.execute("DROP TABLE IF EXISTS account_intent, resolved_events, raw_events CASCADE")
        init_schema(c)
    backfill(28, END)
    with connect() as c:
        yield c


def test_in_market_accounts_rank_on_top(conn):
    top = conn.execute(
        "SELECT company_domain FROM account_intent ORDER BY intent_rank, company_domain LIMIT 4"
    ).fetchall()
    surging = {"contoso-health.example", "litware.example", "woodgrove.example", "blueyonder.example"}
    assert {r["company_domain"] for r in top} == surging


def test_sql_score_matches_python(conn):
    from acctsignal.scoring import intent_score

    for r in conn.execute("SELECT * FROM account_intent").fetchall():
        assert r["intent_score"] == intent_score(r["surge_ratio"], r["pricing_7d"], r["sessions_7d"])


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
    assert coho is None or coho["intent_score"] < 50


def test_rerun_is_idempotent(conn):
    from acctsignal.pipeline import run_day

    before = conn.execute("SELECT count(*) AS n FROM raw_events").fetchone()["n"]
    run_day(END, anchor=END)
    after = conn.execute("SELECT count(*) AS n FROM raw_events").fetchone()["n"]
    assert before == after


def test_api(conn):
    from fastapi.testclient import TestClient

    from api.main import app

    c = TestClient(app)
    assert c.get("/identify", params={"ip": "198.18.8.9"}).json()["company_domain"] == "woodgrove.example"
    assert c.get("/accounts/woodgrove.example").json()["recommended_action"] == "sales_outreach"
    assert c.get("/accounts/nope.example").status_code == 404
    d = c.get("/diagnose", params={"ip": "203.0.113.10"}).json()
    assert d["counted_for_intent"] is False
