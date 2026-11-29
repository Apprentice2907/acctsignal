"""Daily AcctSignal run:

  ingest -> resolve (+ bot filter) -> quality_gate -> attribution_audit -> score -> similarity

Each task handles one logical date ({{ ds }}), is idempotent (retries and
`airflow dags backfill` are safe) and records itself in the pipeline_runs table, which
/health and the dashboard read. If the quality gate fails, nothing downstream runs, so
yesterday's scores stay published instead of wrong ones. See RUNBOOK.md.
"""

from datetime import date, datetime, timedelta

from airflow.decorators import dag, task


def _run(step: str, ds: str, fn_name: str):
    """Run acctsignal.pipeline.<fn_name>(conn, day) inside a tracked, committed step."""
    from acctsignal import pipeline
    from acctsignal.db import connect, init_schema

    day = date.fromisoformat(ds)
    with connect() as conn:
        init_schema(conn)
        with pipeline.tracked(day, step) as info:
            out = getattr(pipeline, fn_name)(conn, day)
            info["rows"] = out if isinstance(out, int) else out.get("events", out.get("raw"))
            info["details"] = out if isinstance(out, dict) else None
    return out


@dag(
    dag_id="acctsignal_daily",
    schedule="@daily",
    start_date=datetime(2026, 11, 1),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 2, "retry_delay": timedelta(minutes=2),
                  "execution_timeout": timedelta(minutes=30)},
    tags=["acctsignal"],
    doc_md=__doc__,
)
def acctsignal_daily():
    @task
    def ingest(ds=None) -> int:
        return _run("ingest", ds, "ingest")

    @task
    def resolve(_ingested: int, ds=None) -> dict:
        return _run("resolve", ds, "resolve_day")

    @task
    def quality_gate(_counts: dict, ds=None) -> dict:
        return _run("quality_gate", ds, "check_quality")   # raises -> run fails, nothing publishes

    @task
    def attribution_audit(_quality: dict, ds=None) -> int:
        return _run("attribution_audit", ds, "audit_attribution")

    @task
    def score(_alerts: int, ds=None) -> int:
        return _run("score", ds, "build_intent")

    @task
    def similarity(_scored: int, ds=None) -> int:
        return _run("similarity", ds, "build_similarity")

    similarity(score(attribution_audit(quality_gate(resolve(ingest())))))


acctsignal_daily()
