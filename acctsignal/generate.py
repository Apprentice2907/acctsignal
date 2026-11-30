"""Synthetic web-traffic generator.

Produces a realistic mix for one day: human sessions from company networks, consumer
ISP visitors, crawler noise, a scraper hammering from a datacenter, and VPN traffic
that a naive resolver would misattribute. A few companies "surge" (more visits,
heavier on pricing pages) during the last 7 days before `anchor`, so the intent
score has something real to find.

Two misattribution traps that pass the naive bot rules:
  * an uptime monitor with a browser UA polling /pricing every 5 minutes from inside
    Margie's Travel's block (caught by the machine_cadence bot rule)
  * a shared egress proxy registered inside Tailspin's block: real humans, but almost
    all of the account's traffic comes from one IP (caught by the attribution audit)

`scale` multiplies session counts for load testing; scale=1 is the default dataset.
"""

from __future__ import annotations

import ipaddress
import random
import uuid
from datetime import date, datetime, time, timedelta
from urllib.parse import urlsplit

COMPANY_BLOCKS = [f"198.18.{i}.0/24" for i in range(1, 21)]
IN_MARKET = {  # ground truth for scoring evaluation
    "198.18.2.0/24", "198.18.5.0/24", "198.18.8.0/24", "198.18.16.0/24",
}
IN_MARKET_DOMAINS = {"contoso-health.example", "litware.example", "woodgrove.example",
                     "blueyonder.example"}
MONITOR_BLOCK = "198.18.14.0/24"   # Margie's Travel
PROXY_IP = "198.18.4.77"         # inside Tailspin Airways' block
HOSTING = "203.0.113.0/25"
VPN = "203.0.113.128/25"
ISP = "192.0.2.0/24"

PAGES = {
    "pricing": ["/pricing", "/pricing/enterprise", "/demo"],
    "integrations": ["/integrations/salesforce", "/integrations/hubspot", "/integrations/snowflake"],
    "case_studies": ["/customers/fintech", "/customers/healthcare"],
    "docs": ["/docs/api", "/docs/getting-started", "/docs/webhooks"],
    "blog": ["/blog/abm-playbook", "/blog/intent-data-101", "/blog/b2b-attribution"],
    "careers": ["/careers", "/careers/engineering"],
}
TOPIC_BY_PATH = {p: t for t, paths in PAGES.items() for p in paths}
# Section prefixes, so /docs/api/v2/auth or /blog/any-new-post still get a topic.
TOPIC_PREFIXES = [("/pricing", "pricing"), ("/demo", "pricing"), ("/integrations", "integrations"),
                  ("/customers", "case_studies"), ("/docs", "docs"), ("/blog", "blog"),
                  ("/careers", "careers")]

BROWSER_UA = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/18.1 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0",
]
BOT_UA = [
    "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "python-requests/2.32.3",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 HeadlessChrome/131.0 Safari/537.36",
]


def topic_for(url: str) -> str:
    """Topic of a page view. Accepts what trackers actually send: full URLs, query
    strings, fragments, trailing slashes and mixed case."""
    path = urlsplit(url.strip()).path.lower().rstrip("/") or "/"
    if path in TOPIC_BY_PATH:
        return TOPIC_BY_PATH[path]
    for prefix, topic in TOPIC_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return topic
    return "other"


def _rand_ip(rng: random.Random, cidr: str) -> str:
    net = ipaddress.ip_network(cidr)
    return str(net.network_address + rng.randrange(1, net.num_addresses - 1))


def _session(rng, day, ip, ua, n_pages, weights, burst=False):
    sid = uuid.UUID(int=rng.getrandbits(128)).hex[:16]
    t = datetime.combine(day, time(rng.randrange(7, 22), rng.randrange(60)))
    topics, w = zip(*weights.items(), strict=False)
    out = []
    for _ in range(n_pages):
        topic = rng.choices(topics, w)[0]
        url = rng.choice(PAGES[topic])
        out.append({
            "event_id": uuid.UUID(int=rng.getrandbits(128)).hex,
            "ts": t, "ip": ip, "user_agent": ua, "url": url, "session_id": sid,
        })
        t += timedelta(seconds=rng.randint(1, 2) if burst else rng.randint(15, 240))
    return out


NORMAL_MIX = {"blog": 4, "docs": 2, "integrations": 1, "case_studies": 1, "pricing": 1, "careers": 1}
SURGE_MIX = {"pricing": 5, "integrations": 3, "case_studies": 3, "docs": 2, "blog": 1, "careers": 0.2}


def generate_day(day: date, anchor: date | None = None, seed: int = 7,
                 scale: int = 1) -> list[dict]:
    """All events for `day`. Same (day, anchor, seed) always yields the same data,
    so pipeline reruns are reproducible."""
    anchor = anchor or day
    rng = random.Random(f"{seed}-{day.isoformat()}")
    surging = 0 <= (anchor - day).days < 7
    events: list[dict] = []

    for block in COMPANY_BLOCKS:
        hot = surging and block in IN_MARKET
        for _ in range((rng.randint(6, 10) if hot else rng.randint(0, 3)) * scale):
            events += _session(rng, day, _rand_ip(rng, block), rng.choice(BROWSER_UA),
                               rng.randint(2, 7), SURGE_MIX if hot else NORMAL_MIX)

    for _ in range(rng.randint(15, 25) * scale):          # consumer visitors
        events += _session(rng, day, _rand_ip(rng, ISP), rng.choice(BROWSER_UA),
                           rng.randint(1, 4), NORMAL_MIX)
    for _ in range(rng.randint(5, 10) * scale):           # VPN users: humans, but unattributable
        events += _session(rng, day, _rand_ip(rng, VPN), rng.choice(BROWSER_UA),
                           rng.randint(1, 4), NORMAL_MIX)
    for _ in range(rng.randint(3, 6) * scale):            # crawlers that say who they are
        events += _session(rng, day, _rand_ip(rng, rng.choice([ISP, HOSTING])),
                           rng.choice(BOT_UA), rng.randint(5, 20), NORMAL_MIX)
    # A scraper with a browser UA from a company block: only the burst rule catches it.
    events += _session(rng, day, _rand_ip(rng, "198.18.12.0/24"), BROWSER_UA[0],
                       60, NORMAL_MIX, burst=True)

    # Uptime monitor: one browser-UA request to /pricing every 5 minutes, all day.
    mon_ip, mon_sid = _rand_ip(rng, MONITOR_BLOCK), f"mon-{day:%Y%m%d}"
    start = datetime.combine(day, time(0, 0))
    for i in range(288):
        events.append({"event_id": uuid.UUID(int=rng.getrandbits(128)).hex,
                       "ts": start + timedelta(minutes=5 * i), "ip": mon_ip,
                       "user_agent": BROWSER_UA[1], "url": "/pricing", "session_id": mon_sid})
    # Shared egress proxy: several real people a day, all behind one IP.
    for _ in range(rng.randint(4, 6)):
        events += _session(rng, day, PROXY_IP, rng.choice(BROWSER_UA),
                           rng.randint(2, 6), NORMAL_MIX)

    events.sort(key=lambda e: e["ts"])
    return events
