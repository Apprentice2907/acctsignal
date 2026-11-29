"""Account summaries for sales: a sentence, keywords and a recommended action.

The default summarizer is rule-based and deterministic. Anything with the same
signature `(signals: dict) -> dict` can replace it (for example a model-backed one);
evals/run_eval.py scores whichever you pass with --summarizer, so a swap has to
clear the same CI gate before it ships.
"""

from __future__ import annotations

from collections.abc import Callable

from .scoring import IN_MARKET_THRESHOLD

KEYWORDS = {
    "pricing": "pricing evaluation",
    "integrations": "integration research",
    "case_studies": "peer validation",
    "docs": "technical evaluation",
    "blog": "early research",
    "careers": "job seeking",
}
ACTIONS = ("sales_outreach", "nurture", "monitor", "verify_attribution")

Summarizer = Callable[[dict], dict]


def recommended_action(signals: dict) -> str:
    # Traffic dominated by one IP is probably not this company; check before acting.
    if "single_ip_dominance" in (signals.get("alerts") or []):
        return "verify_attribution"
    topics = signals.get("top_topics") or []
    # Employees browsing /careers are job seekers, not buyers.
    if topics and topics[0] == "careers":
        return "monitor"
    score = signals["intent_score"]
    if score >= IN_MARKET_THRESHOLD:
        return "sales_outreach"
    if score >= 25:
        return "nurture"
    return "monitor"


def rule_based(signals: dict) -> dict:
    name = signals["company_name"]
    topics = [t for t in (signals.get("top_topics") or []) if t in KEYWORDS]
    keywords = [KEYWORDS[t] for t in topics]
    action = recommended_action(signals)
    surge = float(signals.get("surge_ratio") or 0)

    if action == "verify_attribution":
        summary = (f"{name} activity comes mostly from a single IP; verify the attribution "
                   f"before outreach.")
    elif action == "monitor" and topics[:1] == ["careers"]:
        summary = f"{name} traffic is mostly careers pages; likely job seekers, not a buying team."
    elif not topics:
        summary = f"{name} has no meaningful activity in the last 7 days."
    else:
        if surge >= 1.5:
            trend = f"visiting {surge:.1f}x more than usual"
        elif surge < 0.8:
            trend = "visiting less than usual"
        else:
            trend = "visiting at a normal rate"
        summary = (f"{name} is {trend}, focused on {', '.join(keywords)} "
                   f"({signals['pricing_7d']} pricing views, {signals['sessions_7d']} sessions in 7 days).")
    return {"summary": summary, "keywords": keywords, "recommended_action": action}
