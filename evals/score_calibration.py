"""Offline evaluation of the intent score against ground truth.

The generator knows which accounts are really in market (generate.IN_MARKET_DOMAINS).
This script runs the full pipeline for several random seeds into a scratch schema,
then measures how well each score formula separates real buyers from noise at the
in-market threshold: precision (of the accounts sent to sales, how many are real) and
recall (of the real buyers, how many were sent).

  python evals/score_calibration.py --seeds 10
  python evals/score_calibration.py --seeds 10 --min-precision 0.95 --min-recall 0.95  # CI gate
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

from acctsignal.config import DATABASE_URL  # noqa: E402
from acctsignal.generate import IN_MARKET_DOMAINS  # noqa: E402
from acctsignal.pipeline import backfill  # noqa: E402
from acctsignal.scoring import IN_MARKET_THRESHOLD, intent_score, intent_score_v1  # noqa: E402

SCHEMA = "calibration"
END = date(2026, 11, 29)
FORMULAS = {"v1": intent_score_v1, "v2": intent_score}


def features_for_seed(seed: int, base_url: str) -> list[dict]:
    with psycopg.connect(base_url, autocommit=True) as c:
        c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        c.execute(f"CREATE SCHEMA {SCHEMA}")
    sep = "&" if "?" in base_url else "?"
    url = f"{base_url}{sep}options=-csearch_path%3D{SCHEMA}"
    backfill(28, END, seed=seed, url=url)
    with psycopg.connect(url, row_factory=dict_row) as c:
        rows = c.execute(
            "SELECT company_domain, surge_ratio, pricing_7d, sessions_7d, visits_7d, alerts "
            "FROM account_intent").fetchall()
    for r in rows:
        r["seed"] = seed
        r["truth"] = r["company_domain"] in IN_MARKET_DOMAINS
    return rows


def evaluate(rows: list[dict], fn) -> dict:
    tp = fp = fn_ = 0
    false_pos: list[str] = []
    for r in rows:
        if r["alerts"]:            # quarantined accounts never go to sales
            pred = False
        else:
            pred = fn(r["surge_ratio"], r["pricing_7d"], r["sessions_7d"], r["visits_7d"]) \
                   >= IN_MARKET_THRESHOLD
        tp += pred and r["truth"]
        fp += pred and not r["truth"]
        fn_ += (not pred) and r["truth"]
        if pred and not r["truth"]:
            false_pos.append(f"seed{r['seed']}:{r['company_domain']}")
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn_) if tp + fn_ else 1.0
    return {"precision": round(precision, 3), "recall": round(recall, 3),
            "tp": tp, "fp": fp, "fn": fn_, "false_positives": false_pos[:10]}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--seeds", type=int, default=10)
    p.add_argument("--database-url", default=DATABASE_URL)
    p.add_argument("--min-precision", type=float)
    p.add_argument("--min-recall", type=float)
    a = p.parse_args()

    rows = [r for s in range(1, a.seeds + 1) for r in features_for_seed(s, a.database_url)]
    with psycopg.connect(a.database_url, autocommit=True) as c:
        c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")

    report = {name: evaluate(rows, fn) for name, fn in FORMULAS.items()}
    print(f"{a.seeds} seeds x {len(rows) // a.seeds} accounts, threshold {IN_MARKET_THRESHOLD}")
    for name, m in report.items():
        print(f"  {name}: precision {m['precision']:.0%}  recall {m['recall']:.0%}  "
              f"(tp {m['tp']}, fp {m['fp']}, fn {m['fn']})")
    (ROOT / "evals" / "calibration_report.json").write_text(json.dumps(report, indent=2),
                                                             encoding="utf-8")
    cur = report["v2"]
    failed = ((a.min_precision is not None and cur["precision"] < a.min_precision)
              or (a.min_recall is not None and cur["recall"] < a.min_recall))
    if failed:
        print("calibration gate: FAILED", cur["false_positives"])
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
