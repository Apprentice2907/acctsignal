"""Heuristic bot / crawler detection.

Three independent signals, each with a reason code so a support engineer can see
*why* an event was dropped (this is the automated-triage part):
  ua_signature   user agent matches a known bot / library / headless browser
  datacenter_ip  request came from a hosting range
  burst_rate     one session sent more than BURST_LIMIT requests in BURST_WINDOW
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Iterable

BOT_UA = re.compile(
    r"bot|crawl|spider|slurp|python-requests|curl/|wget|headlesschrome|phantomjs|"
    r"scrapy|httpclient|go-http-client|java/|okhttp",
    re.IGNORECASE,
)
BURST_LIMIT = 30
BURST_WINDOW = timedelta(seconds=60)


def ua_reason(user_agent: str | None) -> str | None:
    if not user_agent or not user_agent.strip():
        return "ua_signature"          # real browsers always send a UA
    return "ua_signature" if BOT_UA.search(user_agent) else None


def burst_sessions(events: Iterable[dict]) -> set[str]:
    """Return session ids that exceed BURST_LIMIT requests inside any
    BURST_WINDOW (sliding window per session)."""
    by_session: dict[str, list[datetime]] = defaultdict(list)
    for e in events:
        by_session[e["session_id"]].append(e["ts"])

    flagged: set[str] = set()
    for sid, times in by_session.items():
        times.sort()
        window: deque[datetime] = deque()
        for t in times:
            window.append(t)
            while t - window[0] > BURST_WINDOW:
                window.popleft()
            if len(window) > BURST_LIMIT:
                flagged.add(sid)
                break
    return flagged


def classify(event: dict, resolution_kind: str, bursty: set[str]) -> str | None:
    """Return the first bot reason that applies, or None for human traffic."""
    if r := ua_reason(event.get("user_agent")):
        return r
    if resolution_kind == "hosting":
        return "datacenter_ip"
    if event["session_id"] in bursty:
        return "burst_rate"
    return None
