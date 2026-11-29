"""Daily AcctSignal run: ingest -> resolve + bot filter -> quality gate -> intent scores.

Each task handles one logical date ({{ ds }}) and is idempotent, so retries and
`airflow dags backfill` are safe.
"""

from datetime import date, datetime, timedelta

from airflow.decorators import dag, task


@dag(
    dag_id="acctsignal_daily",
    schedule="@daily",
    start_date=datetime(2026, 11, 1),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 2, "retry_delay": timedelta(minutes=2)},
    tags=["acctsignal"],
)
def acctsignal_daily():
    @task
    def ingest(ds=None) -> str:
        from acctsignal.db import connect, init_schema
        from acctsignal.pipeline import ingest as _ingest

        with connect() as conn:
            init_schema(conn)
            _ingest(conn, date.fromisoformat(ds))
        return ds

    @task
    def resolve(day: str) -> dict:   # "ds" is reserved by Airflow for the context value
        from acctsignal.db import connect
        from acctsignal.pipeline import resolve_day

        with connect() as conn:
            return resolve_day(conn, date.fromisoformat(day))

    @task
    def quality_gate(counts: dict, ds=None) -> dict:
        from acctsignal.db import connect
        from acctsignal.pipeline import check_quality

        with connect() as conn:
            return check_quality(conn, date.fromisoformat(ds))   # raises -> run fails

    @task
    def score(_quality: dict, ds=None) -> int:
        from acctsignal.db import connect
        from acctsignal.pipeline import build_intent

        with connect() as conn:
            return build_intent(conn, date.fromisoformat(ds))

    score(quality_gate(resolve(ingest())))


acctsignal_daily()
