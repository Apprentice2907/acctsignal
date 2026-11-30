# AcctSignal

[![ci](https://github.com/Apprentice2907/acctsignal/actions/workflows/ci.yml/badge.svg)](https://github.com/Apprentice2907/acctsignal/actions/workflows/ci.yml)

Work out which companies are visiting a website, throw away bot noise, catch wrong
attributions before a customer reports them, and score each account's buying intent.
A small, end-to-end, tested version of B2B account identification.

**Try it in one command** (needs Docker): `docker compose up api`, then open
<http://localhost:8000>. It seeds 28 days of traffic, scores it and serves the
dashboard. The API image is also published at `ghcr.io/apprentice2907/acctsignal`.

![AcctSignal dashboard: ranked accounts, score trend, lookalikes and attribution alerts](docs/dashboard.png)

## Results

| | |
|---|---|
| **Intent score precision** (accounts sent to sales that really are in market) | **v1 56% → v2 100%**, recall 100%, measured over 5 seeds against ground truth ([calibration](#how-the-score-was-calibrated)) |
| **Support tickets diagnosed automatically** | **11 / 11** labelled tickets get the right root cause and a suggested fix ([`evals/tickets.jsonl`](evals/tickets.jsonl)) |
| **Summary eval** | 19 / 19 hand-labelled cases, CI fails on any regression |
| **Throughput** (one laptop, one core) | 232k events/s ingest with `COPY` (3.3× faster than `executemany`), 33k events/s resolve + bot filter |
| **Tests** | 51 (unit + end-to-end on real Postgres), plus the Airflow DAG run end to end in CI |

All data is synthetic, so the generator knows the truth: which accounts are really
buying, which traffic is a bot and which attribution is wrong. That is what makes the
numbers above measurable.

## Architecture

```mermaid
flowchart LR
    G[Traffic generator<br/>buyers, crawlers, VPNs,<br/>scraper, uptime monitor,<br/>shared proxy] --> R[(raw_events)]
    R --> X[Resolve IP to company<br/>+ 4 bot rules]
    X --> E[(resolved_events)]
    E --> Q{Quality gate}
    Q -- fail --> STOP[Run fails,<br/>yesterday's scores stay up]
    Q -- pass --> AU[Attribution audit<br/>attribution_alerts]
    AU --> S[intent.sql<br/>window functions]
    S --> SUM[Summarizer]
    SUM --> A[(account_intent<br/>+ history)]
    A --> SIM[similarity.sql<br/>lookalike accounts]
    A --> API[FastAPI + dashboard<br/>/diagnose /audit /accounts]
    SUM -. scored by .-> EV[Eval + calibration<br/>CI gates]
```

Orchestrated as an Airflow DAG (`ingest → resolve → quality_gate → attribution_audit →
score → similarity`). Every step is written to a `pipeline_runs` table that `/health`
and the dashboard read. Stored in Postgres, served with FastAPI, and released through
GitHub Actions: lint → tests → eval gates → real DAG run → container image to GHCR.

## What it does

| Piece | Where | What it shows |
|---|---|---|
| IP → company | [`resolve.py`](acctsignal/resolve.py) | Sorted CIDR table + binary search (377k lookups/s). **Misattribution guard:** VPN / cloud egress IPs are never credited to a company. |
| Bot filter | [`bots.py`](acctsignal/bots.py) | Four rules with reason codes: UA signature, datacenter IP, sliding-window burst rate, and **machine cadence** (catches an uptime monitor with a real browser UA polling `/pricing` every 5 minutes, which would otherwise look like 288 pricing views a day). |
| Attribution audit | [`attribution_audit.sql`](acctsignal/sql/attribution_audit.sql) | Flags accounts whose numbers are probably wrong before anyone complains. `single_ip_dominance`: one IP carries 70% of an account's human traffic (a shared proxy), so the account is **quarantined** as `verify_attribution` instead of going to sales. `high_bot_share`: explains in advance why a customer's counts look lower than their logs. |
| Intent score | [`intent.sql`](acctsignal/sql/intent.sql) | `RANGE` window over 7 days against a 28-day baseline (`surge_ratio`), `FILTER` aggregates, `dense_rank`, top-3 topics per account, stale-window handling. The formula is calibrated against ground truth (below). |
| Lookalikes | [`similarity.sql`](acctsignal/sql/similarity.sql) | Cosine similarity of each account's topic mix as a self-join in SQL. Every in-market account's top-3 lookalikes are the other in-market accounts (tested). |
| Quality gate | `pipeline.check_quality` | Fails the run on missing rows, an implausible bot rate, inconsistent reason codes, or hosting IPs attributed to a company. |
| Idempotency + run log | [`pipeline.py`](acctsignal/pipeline.py) | Every step deletes its day before writing (tested). Every step is logged with rows, duration and error, on its own connection, so a failure is recorded even after its transaction rolls back. |
| Ticket triage | `GET /diagnose`, [`triage.py`](acctsignal/triage.py) | Turns "why isn't this visitor showing up?" into one of 9 root-cause codes with a fix: `vpn_or_hosting`, `bot_filtered`, `attribution_suspect`, `not_seen`, … Checked against a labelled ticket set in CI. |
| Domain audit | `GET /audit/{domain}` | Self-service: registered ranges, traffic, bot share by reason, top IPs with share of human traffic, alerts, and a plain-language verdict. |
| Eval harness | [`evals/`](evals/) | 19 hand-labelled cases. Checks action, keyword grounding (no invented topics), keyword relevance, required/forbidden phrases, and that numbers match the data. Fails on any case that passed before. Any summarizer, including a model-backed one, plugs in with `--summarizer module:function`. |
| Real-time ingestion | `POST /events`, [`live.py`](acctsignal/live.py) | Stores events and identifies each visitor immediately (speed layer). Validated with pydantic, idempotent on `event_id` so clients can retry. Session-level bot rules need the whole day, so the nightly batch re-resolves it and replaces the live answer: batch is the source of truth. |
| Dashboard | `GET /` | Ranked accounts, score trend, lookalikes, alerts and pipeline freshness. `/?account=<domain>` links straight to one account. |

## Run it (Windows PowerShell)

Everything in Docker: `docker compose up api` (set `$env:API_PORT=8001` first if port
8000 is taken). For development:

```powershell
python -m venv .venv; .venv\Scripts\pip install -r requirements.txt
docker compose up -d postgres          # Postgres on localhost:5433
.venv\Scripts\python -m acctsignal.pipeline backfill --days 28
.venv\Scripts\uvicorn api.main:app --reload
```

Open <http://localhost:8000> for the dashboard and <http://localhost:8000/docs> for the API. Try:

- `/diagnose?ip=203.0.113.200`: a VPN visitor, explained, with a fix
- `/diagnose?ip=198.18.4.77`: the shared proxy, flagged as `attribution_suspect`
- `/audit/tailspin.example`: the domain audit that catches it
- `/accounts/litware.example/similar`: lookalike accounts
- `POST /events` with `[{"ip": "198.18.2.40", "url": "/pricing", "session_id": "s1"}]`: identified as Contoso Health instantly

**Airflow:** run `docker compose up -d airflow`, open <http://localhost:8080> (the
password is printed in `docker compose logs airflow`) and trigger `acctsignal_daily`.

**Tests, evals, benchmark:**

```powershell
$env:DATABASE_URL="postgresql://acct:acct@localhost:5433/acctsignal"
.venv\Scripts\python -m pytest -q
.venv\Scripts\python evals\run_eval.py
.venv\Scripts\python evals\score_calibration.py --seeds 5
.venv\Scripts\python bench\benchmark.py --scale 100
```

Without `DATABASE_URL`, the end-to-end tests are skipped and the unit tests still run.
Operating it (failed gate, stale data, a wrong-company ticket) is covered in [RUNBOOK.md](RUNBOOK.md).

## How the score was calibrated

The first score (v1) looked right on the default data: the four real buyers ranked
1–4. But it also sent **3 of 7** "sales_outreach" accounts to sales that were just busy
accounts behaving normally. v1 gave credit for a surge ratio of 1.0 (normal) and capped
pricing views at 10, so any large account passed the threshold.

[`evals/score_calibration.py`](evals/score_calibration.py) runs the full pipeline for
several random seeds in a scratch schema and measures precision and recall against the
generator's ground truth. Across 12 seeds, every v1 false positive had a surge below
1.8, and every real buyer had a pricing share above 29%. v2 follows from that:

```
0.5 · clamp((surge − 1) / 2)       normal traffic earns nothing
0.3 · clamp(pricing_share / 0.3)   share of attention, not raw volume
0.2 · clamp(sessions / 50)         breadth of the buying group
```

| | precision | recall |
|---|---|---|
| v1 | 56% | 100% |
| v2 | **100%** | **100%** |

The weakest real buyer scores 80 and the strongest noise account 35, so the threshold
of 50 has a wide margin. CI re-runs this on every push and fails if precision or
recall drops below 95%. The SQL and Python versions of the formula are tested to agree
exactly.

The old eval case `steady-evaluator` (steady pricing views, no surge, labelled
`sales_outreach`) was relabelled `nurture`, because the calibration showed that pattern
*is* the v1 false positive. The gate confirmed no other case changed.

**Honest limit:** synthetic buyers are easier to separate than real ones. On real
traffic the same script would run against closed-won opportunities as labels.

## Bugs the tests caught

A hostile-tester pass (bad input, a fresh machine, an empty database, the database
down, phone-width screens) found 14 bugs. Each is fixed and has a regression test.
The ones worth talking about:

- **A migration that could take the API down.** Every run executed `ALTER TABLE …
  ADD COLUMN IF NOT EXISTS`, which needs an exclusive lock even when there is nothing to
  add. It queued behind any open read and, while queued, blocked every later reader.
  Migrations are now versioned (`schema_version`), run only when out of date, and use
  `lock_timeout` so they fail fast.
- **Live events deleted by the nightly batch.** The batch replaced a day's raw events,
  including the ones that arrived through `POST /events`. `raw_events` now records its
  `source`, so the batch only replaces its own rows and re-resolves the live ones with
  the full-day bot rules.
- **Real URLs never scored.** Topics matched exact paths only, so `/pricing/`,
  `/pricing?utm_source=ad` and `https://site/pricing` all counted as "other", and live
  traffic would never have produced intent. URLs are now normalised and matched by section.
- **IPv6 collided with IPv4.** `::198.18.2.40` resolved to Contoso because both
  addresses have the same integer value, while the genuinely IPv4 `::ffff:198.18.2.40`
  did not. Each IP version now has its own range table.
- Also fixed: a CUBOT phone flagged as a bot, case-sensitive domains, duplicate
  `event_id`s within one request, events from the year 1900 or the future, empty fields,
  a bare 500 when the database is down or empty, `--days 0` silently doing nothing, and a
  dashboard that squeezed into one-word lines on phones.

Earlier, while building it:

- **Cross-connection deadlock (found by running the DAG end to end).** A DAG task ran
  `init_schema()` and then logged the step on a second connection. Postgres takes
  `ACCESS EXCLUSIVE` for `ALTER TABLE … ADD COLUMN IF NOT EXISTS` even when the column
  already exists, so the uncommitted DDL blocked the log insert forever. Postgres can't
  detect that kind of deadlock, because the client holds one side. Fixed: `init_schema`
  commits, and the logger runs with `lock_timeout` so logging can never hang a run.
  There is a regression test.
- **Float vs `NUMERIC` rounding.** `test_sql_score_matches_python` failed with 64 vs 63:
  Python's 63.4999… against Postgres's exact 63.5. The Python mirror now uses `Decimal`.
- **Airflow reserves `ds`.** The first real DAG run failed because a task argument was
  named `ds`. An import check alone would not have caught it, which is why CI now runs
  the DAG end to end.

## Design decisions worth discussing

- **Why not attribute VPN traffic?** A cloud egress IP is shared by thousands of unrelated
  users. Crediting it to whoever owns the ASN is the most common source of
  wrong-company tickets.
- **Why quarantine instead of drop?** A shared-proxy alert might be wrong too. The
  account keeps its score, but its action becomes `verify_attribution`, so a human
  decides before sales calls.
- **Why a quality gate instead of alerts?** Publishing a wrong intent score to sales costs
  more than a late one. Airflow retries twice, then the run fails visibly and
  yesterday's scores stay published. `/health` reports `stale` after 36 hours.
- **Why both SQL and Python scoring?** SQL does the work at warehouse scale; the Python
  mirror makes the formula unit-testable and drives the eval and calibration.

## Next steps

- Load the real [ip2asn](https://iptoasn.com/) dataset (same CSV shape as `data/ip_ranges.csv`).
- Move `intent.sql` and `similarity.sql` to BigQuery or Snowflake (standard SQL apart from `FILTER`).
- Partition `raw_events` by day and move resolution to Spark for billions of events.
- Deploy the published GHCR image to Cloud Run with Cloud SQL.
