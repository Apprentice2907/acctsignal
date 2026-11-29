import json
import subprocess
import sys
from pathlib import Path

from acctsignal.scoring import intent_score, intent_score_v1
from acctsignal.summarize import rule_based

ROOT = Path(__file__).resolve().parent.parent


def test_score_bounds_and_caps():
    assert intent_score(None, 0, 0, 0) == 0
    assert intent_score(10, 100, 100, 100) == 100
    assert intent_score(2.0, 21, 10, 100) == 50


def test_normal_traffic_earns_no_surge_credit():
    # v1 gave a steady, busy account 64 (sent to sales); v2 keeps it below the threshold.
    assert intent_score_v1(1.41, 12, 15) == 64
    assert intent_score(1.41, 12, 15, 67) < 50
    assert intent_score(1.0, 0, 0, 10) == 0


def test_pricing_counts_as_share_not_volume():
    # Same pricing views, very different share of attention.
    assert intent_score(2.0, 10, 20, 30) > intent_score(2.0, 10, 20, 300)


def test_single_ip_dominance_quarantines_the_account():
    out = rule_based({"company_name": "X", "surge_ratio": 2.5, "pricing_7d": 30,
                      "sessions_7d": 40, "visits_7d": 90, "intent_score": 80,
                      "top_topics": ["pricing"], "alerts": ["single_ip_dominance"]})
    assert out["recommended_action"] == "verify_attribution"
    assert "single IP" in out["summary"]


def test_careers_traffic_is_not_sent_to_sales():
    out = rule_based({"company_name": "X", "surge_ratio": 3, "pricing_7d": 0,
                      "sessions_7d": 30, "intent_score": 70, "top_topics": ["careers"]})
    assert out["recommended_action"] == "monitor"


def test_keywords_only_from_viewed_topics():
    out = rule_based({"company_name": "X", "surge_ratio": 2, "pricing_7d": 3,
                      "sessions_7d": 5, "intent_score": 40, "top_topics": ["docs"]})
    assert out["keywords"] == ["technical evaluation"]


def test_eval_gate_passes_against_baseline():
    r = subprocess.run([sys.executable, str(ROOT / "evals" / "run_eval.py")],
                       capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stdout + r.stderr


def test_eval_gate_catches_a_regression(tmp_path):
    bad = tmp_path / "bad_summarizer.py"
    bad.write_text(
        "from acctsignal.summarize import rule_based\n"
        "def always_outreach(s):\n"
        "    out = rule_based(s)\n"
        "    out['recommended_action'] = 'sales_outreach'\n"
        "    return out\n",
        encoding="utf-8",
    )
    r = subprocess.run(
        [sys.executable, str(ROOT / "evals" / "run_eval.py"),
         "--summarizer", "bad_summarizer:always_outreach"],
        capture_output=True, text=True, cwd=ROOT,
        env={**__import__("os").environ, "PYTHONPATH": f"{tmp_path}{__import__('os').pathsep}{ROOT}"},
    )
    assert r.returncode == 1
    assert "regression" in r.stdout
    json.loads((ROOT / "evals" / "report.json").read_text())  # report still written
