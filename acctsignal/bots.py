"""Heuristic bot / crawler detection.

Four independent signals, each with a reason code so a support engineer can see
*why* an event was dropped (this is the automated-triage part):
  ua_signature     user agent matches a known bot / library / headless browser
  datacenter_ip    request came from a hosting range
  burst_rate       one session sent more than BURST_LIMIT requests in BURST_WINDOW
  machine_cadence  a long session whose requests arrive at near-constant intervals
                   (uptime monitors, schedulers): humans are never that regular
"""

from __future__ import annotations

import re
import statistics
from collections import defaultdict, deque
from collections.abc import Iterable
from datetime import datetime, timedelta

BOT_UA = re.compile(
    r"(?<!cu)bot|crawl|spider|slurp|python-requests|curl/|wget|headlesschrome|phantomjs|"
    r"scrapy|httpclient|go-http-client|java/|okhttp",
    re.IGNORECASE,
)
BURST_LIMIT = 30
BURST_WINDOW = timedelta(seconds=60)
CADENCE_MIN_EVENTS = 20
CADENCE_MAX_CV = 0.1     # stdev / mean of the gaps between requests


def ua_reason(user_agent: str | None) -> str | None:
    if not user_agent or not user_agent.strip():
        return "ua_signature"          # real browsers always send a UA
    return "ua_signature" if BOT_UA.search(user_agent) else None


def _times_by_session(events: Iterable[dict]) -> dict[str, list[datetime]]:
    by_session: dict[str, list[datetime]] = defaultdict(list)
    for e in events:
        by_session[e["session_id"]].append(e["ts"])
    for times in by_session.values():
        times.sort()
    return by_session


def burst_sessions(events: Iterable[dict]) -> set[str]:
    """Return session ids that exceed BURST_LIMIT requests inside any
    BURST_WINDOW (sliding window per session)."""
    flagged: set[str] = set()
    for sid, times in _times_by_session(events).items():
        window: deque[datetime] = deque()
        for t in times:
            window.append(t)
            while t - window[0] > BURST_WINDOW:
                window.popleft()
            if len(window) > BURST_LIMIT:
                flagged.add(sid)
                break
    return flagged


def cadence_sessions(events: Iterable[dict]) -> set[str]:
    """Return session ids with at least CADENCE_MIN_EVENTS requests whose gaps have a
    coefficient of variation below CADENCE_MAX_CV."""
    flagged: set[str] = set()
    for sid, times in _times_by_session(events).items():
        if len(times) < CADENCE_MIN_EVENTS:
            continue
        gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:], strict=False)]
        mean = statistics.fmean(gaps)
        if mean > 0 and statistics.pstdev(gaps) / mean < CADENCE_MAX_CV:
            flagged.add(sid)
    return flagged


def classify(event: dict, resolution_kind: str, bursty: set[str],
             cadenced: set[str] = frozenset()) -> str | None:
    """Return the first bot reason that applies, or None for human traffic."""
    if r := ua_reason(event.get("user_agent")):
        return r
    if resolution_kind == "hosting":
        return "datacenter_ip"
    if event["session_id"] in bursty:
        return "burst_rate"
    if event["session_id"] in cadenced:
        return "machine_cadence"
    return None
