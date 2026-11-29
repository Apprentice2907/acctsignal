# AcctSignal

Identify which companies visit a website, filter out bot noise, and score each account's
buying intent: a small, end-to-end version of B2B account identification.

```mermaid
flowchart LR
    G[Traffic generator<br/>humans, crawlers,<br/>VPNs, scrapers] --> R[(raw_events)]
    R --> X[Resolve IP to company<br/>+ bot filter]
    X --> E[(resolved_events)]
    E --> Q{Quality gate}
    Q -- fail --> STOP[Run fails,<br/>no scores published]
    Q -- pass --> S[intent.sql<br/>window functions]
    S --> SUM[Summarizer]
    SUM --> A[(account_intent)]
    A --> API[FastAPI<br/>/accounts /identify /diagnose]
    SUM -. scored by .-> EV[Eval harness<br/>CI regression gate]
```

Orchestrated as an Airflow DAG (`ingest → resolve → quality_gate → score`), stored in
Postgres, served with FastAPI, tested end to end in GitHub Actions.

## What it does

| Piece | File | What it shows |
|---|---|---|
| IP → company | `acctsignal/resolve.py` | Sorted CIDR table + binary search. **Misattribution guard:** VPN / cloud egress IPs are never credited to a company. |
| Bot filter | `acctsignal/bots.py` | Three rules with reason codes: UA signature, datacenter IP, sliding-window burst rate. The burst rule catches a scraper that fakes a browser UA from inside a real company's network. |
| Intent score | `acctsignal/sql/intent.sql` | `RANGE` window over 7 days vs a 28-day baseline (`surge_ratio`), `FILTER` aggregates, `dense_rank`, top-3 topics per account, stale-window handling. |
| Quality gate | `pipeline.check_quality` | Fails the run on missing rows, a bot rate outside 2–60%, inconsistent reason codes, or hosting IPs attributed to a company. |
| Idempotency | `pipeline.py` | Every step deletes its day before writing, so retries and backfills never double-count (tested). |
| Self-service triage | `GET /diagnose` | Answers "why isn't this visitor showing up?" with the resolution, bot verdict and history, without an engineer reading logs. |
| Eval harness | `evals/` | 16 hand-labelled cases. Checks action, keyword grounding (no invented topics), required/forbidden phrases, and that numbers match the data. CI fails if any case that passed before now fails. |

All data is synthetic: company names are Microsoft's fictional sample companies, IPs come
from ranges reserved for testing (`198.18.0.0/15`, `203.0.113.0/24`, `192.0.2.0/24`), and
domains end in `.example`.

## Run it (Windows PowerShell)

```powershell
python -m venv .venv; .venv\Scripts\pip install -r requirements.txt
docker compose up -d postgres          # Postgres on localhost:5433
.venv\Scripts\python -m acctsignal.pipeline backfill --days 28
.venv\Scripts\uvicorn api.main:app --reload
```

Then open <http://localhost:8000/docs> and try:

- `/accounts`: ranked accounts with summaries
- `/identify?ip=198.18.2.40`: Contoso Health
- `/diagnose?ip=203.0.113.10`: a VPN IP, explained and not counted

**Airflow:** run `docker compose up -d airflow`, open <http://localhost:8080> (the
password is printed in `docker compose logs airflow`) and trigger `acctsignal_daily`.
Run the backfill first so the 28-day window has history.

**Tests and eval:**

```powershell
$env:DATABASE_URL="postgresql://acct:acct@localhost:5433/acctsignal"; .venv\Scripts\python -m pytest -q
.venv\Scripts\python evals\run_eval.py
```

Without `DATABASE_URL`, the end-to-end tests are skipped and the unit tests still run.

## The eval gate

```
16 cases, pass rate 94%
  action    94%
  grounded  100%
  ...
  FAIL steady-evaluator: ['action']
gate: passed
```

`steady-evaluator` is a **known, documented miss**. An account with 8 pricing views in a
week but no traffic surge is a real buyer, but the score formula weights surge most, so
it lands on `nurture`. It stays in the set so a fix shows up as a measured improvement:
run `--update-baseline` to accept it. Any summarizer, including a model-backed one, can be
plugged in with `--summarizer module:function` and must clear the same gate before it
ships.

## Design decisions worth discussing

- **Why not attribute VPN traffic?** A cloud egress IP is shared by thousands of unrelated
  users. Crediting it to whoever owns the ASN is the most common source of
  wrong-company tickets.
- **Why a quality gate instead of alerts?** Publishing a wrong intent score to sales costs
  more than a late one. Airflow retries twice, then the run fails visibly.
- **Why both SQL and Python scoring?** SQL does the work at warehouse scale; the Python
  mirror makes the formula unit-testable. `test_sql_score_matches_python` caught a real
  bug: float rounding (63.4999 → 63) disagreed with Postgres `NUMERIC` (63.5 → 64), so the
  mirror now uses `Decimal`.

## Next steps

- Load the real [ip2asn](https://iptoasn.com/) dataset (same CSV shape as `data/ip_ranges.csv`).
- Move `intent.sql` to BigQuery or Snowflake (it is standard SQL apart from `FILTER`).
- Fix `steady-evaluator`: add a pricing-depth term to the score and re-baseline.
- Deploy the API to Cloud Run with a managed Postgres.
