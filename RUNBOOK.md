# AcctSignal runbook

What to do when something goes wrong. Every command assumes `DATABASE_URL` is set and
the virtualenv is active.

## Where to look first

| Question | Where |
|---|---|
| Did last night's run finish? | `GET /health`: `ok`, `stale` (no successful score in 36 h) or `no_data` |
| Which step failed, and why? | `GET /runs?limit=20`, or `SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT 20` |
| Airflow view | `acctsignal_daily` in the Airflow UI; each task's log has the same error text |

## The quality gate failed

The run stops before scoring, so **yesterday's scores stay published**. Nothing wrong
reaches sales. The error names the check:

| Error | Likely cause | Action |
|---|---|---|
| `no raw events` | Upstream feed missing or late | Check the source, then clear the `ingest` task to re-run |
| `N raw events were not resolved` | `resolve` crashed partway | Re-run `resolve`; it deletes and rewrites the day |
| `bot rate X% outside 2%-80%` | A new crawler wave, or a broken bot rule | `SELECT bot_reason, count(*) FROM resolved_events WHERE day = '<day>' GROUP BY 1`. A single reason jumping means that rule needs review |
| `inconsistent bot_reason` | Code bug in `bots.classify` | Fix it, add a test, re-run the day |
| `hosting IPs attributed to a company` | `data/ip_ranges.csv` has a company range overlapping a hosting range | Fix the CSV. The resolver rejects overlaps at load, so this means a hosting range was entered as `company` |

Every step is idempotent, so re-running a day is always safe:

```powershell
python -m acctsignal.pipeline run --day 2026-11-29
```

## "Why isn't this visitor showing up?" / "Why are we credited to the wrong company?"

1. `GET /diagnose?ip=<ip>&user_agent=<ua>` returns a `root_cause` and a `fix`:

   | root_cause | Meaning | Usual answer |
   |---|---|---|
   | `vpn_or_hosting` | VPN or cloud egress | Expected; never attributed |
   | `consumer_isp` | Home broadband | Expected; never attributed |
   | `unknown_range` | No range covers the IP | Add the customer's range to `data/ip_ranges.csv` and re-run the affected days |
   | `bot_filtered` | Every event matched a bot rule | Check the reason; if a real person is behind it, add a rule exception plus a test |
   | `bot_user_agent` | The reported UA matches a bot signature | Same as above |
   | `not_seen` | Valid company IP, no events | Tracking tag missing on those pages, or outside the 28-day window |
   | `attribution_suspect` | Counted, but this IP carries most of the account's traffic | Likely a shared proxy; confirm with the customer, then remove it from their range |
   | `counted` | Working as intended | Close the ticket |

2. For a whole company: `GET /audit/<domain>` shows ranges, traffic, bot share by
   reason, top IPs and alerts, plus a verdict.
3. When the ticket shows a new pattern, add it to `evals/tickets.jsonl` so the fix is
   locked in by CI.

## An account is quarantined (`verify_attribution`)

The attribution audit found one IP carrying more than 50% of the account's human
traffic. See the evidence in `GET /alerts` or `/audit/<domain>`. If the IP really belongs
to the company (a small office behind one NAT), the alert is a false positive. Raise the
threshold in `attribution_audit.sql` only after adding a test case that covers it.

## Changing the score or the summarizer

1. Change `acctsignal/sql/intent.sql` **and** `acctsignal/scoring.py` together.
   `test_sql_score_matches_python` fails if they drift.
2. Run `python evals/score_calibration.py --seeds 10`. Precision and recall must not drop.
3. Run `python evals/run_eval.py`. Any case that passed before must still pass. If a
   label was wrong, change it in `evals/cases.jsonl` with a `note` explaining why, then
   run `--update-baseline`.

## Changing the database schema

Edit `acctsignal/sql/schema.sql` with idempotent DDL (`IF NOT EXISTS`) and bump
`SCHEMA_VERSION` in `acctsignal/db.py`. The next run or API start applies it once.
Migrations run with `lock_timeout = 10s`. If one fails with a lock timeout, find the
long-running query blocking it (`SELECT pid, state, query FROM pg_stat_activity`) and
re-run once it has finished.

## After deploying new pipeline code

Restart the Airflow scheduler and workers (`docker compose restart airflow`). A
long-running scheduler can keep old modules imported in its forked task processes, so
tasks run the previous code until it restarts. During development this re-created a
fixed lock bug until the scheduler was restarted.
