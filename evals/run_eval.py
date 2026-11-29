"""Score a summarizer against hand-labelled cases and gate on regressions.

  python evals/run_eval.py                      # run + compare to baseline (CI does this)
  python evals/run_eval.py --update-baseline    # accept the current results
  python evals/run_eval.py --summarizer mypkg.mod:func

Checks per case:
  action        recommended_action equals the labelled action
  grounded      every keyword comes from a topic the account actually viewed
                (catches invented topics, the main failure of generated summaries)
  includes      summary contains each must_include phrase
  excludes      summary contains no must_not_include phrase
  numbers       any "N pricing views" / "N sessions" in the summary match the data
  relevant      the keyword for the account's leading topic is present (keyword recall:
                a grounded but irrelevant keyword list still fails)

Gate: fails if any case that passed in baseline.json now fails, or if the case
pass rate drops below the baseline rate. New passes are fine; accept them with
--update-baseline.
"""

from __future__ import annotations

import argparse
import importlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from acctsignal.scoring import intent_score  # noqa: E402
from acctsignal.summarize import KEYWORDS  # noqa: E402

HERE = Path(__file__).resolve().parent
CHECKS = ("action", "grounded", "includes", "excludes", "numbers", "relevant")


def load_cases(path: Path) -> list[dict]:
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    for c in cases:  # the eval set itself must be consistent with the scoring formula
        s = c["signals"]
        want = intent_score(s["surge_ratio"], s["pricing_7d"], s["sessions_7d"], s["visits_7d"])
        if want != s["intent_score"]:
            raise SystemExit(f"case {c['id']}: intent_score {s['intent_score']} != formula {want}")
    return cases


def score_case(case: dict, out: dict) -> dict[str, bool]:
    s, exp = case["signals"], case["expected"]
    summary = out["summary"].lower()
    allowed = {KEYWORDS[t] for t in s["top_topics"] if t in KEYWORDS}

    numbers_ok = True
    for pattern, field in ((r"(\d+) pricing views?", "pricing_7d"), (r"(\d+) sessions?", "sessions_7d")):
        for m in re.finditer(pattern, summary):
            numbers_ok &= int(m.group(1)) == s[field]

    lead = next((t for t in s["top_topics"] if t in KEYWORDS), None)
    return {
        "action": out["recommended_action"] == exp["action"],
        "grounded": all(k in allowed for k in out["keywords"]),
        "includes": all(p.lower() in summary for p in exp["must_include"]),
        "excludes": not any(p.lower() in summary for p in exp["must_not_include"]),
        "numbers": numbers_ok,
        "relevant": lead is None or KEYWORDS[lead] in out["keywords"],
    }


def run(summarizer, cases: list[dict]) -> dict:
    results = {}
    for c in cases:
        out = summarizer(c["signals"])
        checks = score_case(c, out)
        results[c["id"]] = {"passed": all(checks.values()), "checks": checks, "output": out}
    n = len(results)
    return {
        "cases": n,
        "pass_rate": round(sum(r["passed"] for r in results.values()) / n, 3),
        "by_check": {k: round(sum(r["checks"][k] for r in results.values()) / n, 3) for k in CHECKS},
        "results": results,
    }


def gate(report: dict, baseline: dict) -> list[str]:
    problems = []
    for cid, prev in baseline["results"].items():
        now = report["results"].get(cid)
        if prev["passed"] and (now is None or not now["passed"]):
            failed = [k for k, v in (now or {"checks": {}})["checks"].items() if not v]
            problems.append(f"regression: {cid} passed before, now fails {failed or 'missing'}")
    if report["pass_rate"] < baseline["pass_rate"]:
        problems.append(f"pass rate {report['pass_rate']} < baseline {baseline['pass_rate']}")
    return problems


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--summarizer", default="acctsignal.summarize:rule_based")
    p.add_argument("--cases", type=Path, default=HERE / "cases.jsonl")
    p.add_argument("--baseline", type=Path, default=HERE / "baseline.json")
    p.add_argument("--update-baseline", action="store_true")
    a = p.parse_args()

    mod, fn = a.summarizer.split(":")
    summarizer = getattr(importlib.import_module(mod), fn)
    report = run(summarizer, load_cases(a.cases))

    print(f"{report['cases']} cases, pass rate {report['pass_rate']:.0%}")
    for k, v in report["by_check"].items():
        print(f"  {k:<9} {v:.0%}")
    for cid, r in report["results"].items():
        if not r["passed"]:
            print(f"  FAIL {cid}: {[k for k, v in r['checks'].items() if not v]}")
    (HERE / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    if a.update_baseline:
        a.baseline.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"baseline updated: {a.baseline}")
        return 0
    if not a.baseline.exists():
        print("no baseline yet; run with --update-baseline")
        return 1
    problems = gate(report, json.loads(a.baseline.read_text(encoding="utf-8")))
    for msg in problems:
        print("GATE", msg)
    print("gate:", "FAILED" if problems else "passed")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
