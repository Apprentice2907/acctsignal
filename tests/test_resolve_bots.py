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


def test_machine_cadence_catches_monitors_not_humans():
    t0 = datetime(2026, 11, 29, 0)
    monitor = [{"session_id": "m", "ts": t0 + timedelta(minutes=5 * i)} for i in range(30)]
    # A long human session: irregular gaps between 15 s and 4 min.
    gaps = [15, 200, 40, 90, 240, 30, 75, 160, 20, 110] * 3
    human, t = [], t0
    for g in gaps:
        t += timedelta(seconds=g)
        human.append({"session_id": "h", "ts": t})
    short = [{"session_id": "s", "ts": t0 + timedelta(minutes=i)} for i in range(5)]
    assert bots.cadence_sessions(monitor + human + short) == {"m"}


def test_every_bot_rule_fires_on_generated_day():
    day = generate_day(date(2026, 11, 29))
    bursty, cadenced = bots.burst_sessions(day), bots.cadence_sessions(day)
    reasons = {bots.classify(e, R.resolve(e["ip"]).kind, bursty, cadenced) for e in day}
    assert reasons == {"ua_signature", "datacenter_ip", "burst_rate", "machine_cadence", None}


def test_scale_multiplies_volume_deterministically():
    d = date(2026, 11, 29)
    small, big = generate_day(d), generate_day(d, scale=5)
    assert len(big) > 3 * len(small)
    assert big == generate_day(d, scale=5)


def test_ranges_for_domain():
    assert R.ranges_for("contoso-health.example") == [
        {"cidr": "198.18.2.0/24", "asn": 64602, "company_name": "Contoso Health"}]
    assert R.ranges_for("nope.example") == []


def test_ipv6_never_collides_with_ipv4_ranges():
    # ::198.18.2.40 has the same integer value as 198.18.2.40 but is a different address.
    assert R.resolve("::198.18.2.40").kind == "unknown"
    assert R.resolve("2001:db8::1").kind == "unknown"
    # An IPv4-mapped IPv6 address *is* the IPv4 address.
    assert R.resolve("::ffff:198.18.2.40").company_domain == "contoso-health.example"
    assert R.resolve(" 198.18.2.40 ").company_domain == "contoso-health.example"


def test_device_names_are_not_bots():
    assert bots.ua_reason("Mozilla/5.0 (Linux; Android 10; CUBOT X30) Chrome/120 Mobile Safari") is None
    assert bots.ua_reason("Mozilla/5.0 (compatible; bingbot/2.0)") == "ua_signature"
    assert bots.ua_reason("Mozilla/5.0 (compatible; AhrefsBot/7.0)") == "ua_signature"


def test_topics_from_real_world_urls():
    from acctsignal.generate import topic_for

    for url, topic in [("/pricing", "pricing"), ("/pricing/", "pricing"),
                       ("/pricing?utm_source=ad#plans", "pricing"), ("/Pricing", "pricing"),
                       ("https://www.example.com/demo", "pricing"), ("/docs/api/v2/auth", "docs"),
                       ("/blog/new-post", "blog"), ("/careers/engineering/123", "careers"),
                       ("/customers/retail", "case_studies"), ("/pricingx", "other"), ("/", "other")]:
        assert topic_for(url) == topic, url


def test_cli_rejects_nonsense_day_counts():
    import pytest

    from acctsignal.pipeline import main

    for bad in ("0", "-3", "400", "abc"):
        with pytest.raises(SystemExit) as e:
            main(["backfill", "--days", bad])
        assert e.value.code == 2
