from datetime import date, datetime, timedelta

from acctsignal import bots
from acctsignal.generate import generate_day
from acctsignal.resolve import IpResolver

R = IpResolver()


def test_company_ip_resolves():
    r = R.resolve("198.18.2.40")
    assert r.kind == "company"
    assert r.company_domain == "contoso-health.example"
    assert r.confidence > 0.9


def test_range_edges():
    assert R.resolve("198.18.2.0").company_domain == "contoso-health.example"
    assert R.resolve("198.18.2.255").company_domain == "contoso-health.example"
    assert R.resolve("198.18.21.1").kind == "unknown"     # just past the last block


def test_vpn_and_hosting_are_never_attributed():
    for ip in ("203.0.113.5", "203.0.113.200"):
        r = R.resolve(ip)
        assert r.kind == "hosting" and r.company_domain is None


def test_invalid_and_unknown():
    assert R.resolve("not-an-ip").kind == "invalid"
    assert R.resolve("8.8.8.8").kind == "unknown"


def test_ua_signatures():
    assert bots.ua_reason("python-requests/2.32.3") == "ua_signature"
    assert bots.ua_reason("Mozilla/5.0 (compatible; Googlebot/2.1)") == "ua_signature"
    assert bots.ua_reason("") == "ua_signature"
    assert bots.ua_reason("Mozilla/5.0 (Windows NT 10.0) Chrome/131.0 Safari/537.36") is None


def test_burst_window_is_sliding():
    t0 = datetime(2026, 11, 29, 10)
    fast = [{"session_id": "a", "ts": t0 + timedelta(seconds=i)} for i in range(31)]
    slow = [{"session_id": "b", "ts": t0 + timedelta(seconds=3 * i)} for i in range(40)]
    assert bots.burst_sessions(fast + slow) == {"a"}


def test_generator_is_deterministic_and_mixed():
    a = generate_day(date(2026, 11, 29))
    b = generate_day(date(2026, 11, 29))
    assert a == b
    reasons = set()
    bursty = bots.burst_sessions(a)
    for e in a:
        reasons.add(bots.classify(e, R.resolve(e["ip"]).kind, bursty))
    # Every bot rule fires on a normal day, and most traffic is human.
    assert {"ua_signature", "datacenter_ip", "burst_rate", None} <= reasons
