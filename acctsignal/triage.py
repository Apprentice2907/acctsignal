"""Automated ticket triage and self-service domain audit.

Most identification tickets are one of a handful of questions: "why isn't this visitor
showing up?", "why is this IP credited to the wrong company?", "why are our numbers
lower than our logs?". Each function here answers one with a root-cause code and a
suggested fix, so support can resolve the ticket without an engineer reading logs.

Root causes returned by diagnose_ip:
  counted              the IP's human traffic counts toward the company's intent
  attribution_suspect  counted, but this IP carries most of the account's traffic
  bot_user_agent       the reported user agent is filtered as automated
  bot_filtered         every event from the IP was filtered by a bot rule
  not_seen             valid company IP, but no events from it in the warehouse
  vpn_or_hosting       VPN / cloud egress: cannot be tied to one company
  consumer_isp         home broadband: cannot be tied to a company
  unknown_range        the IP is in no known range
  invalid_ip           not an IP address
"""

from __future__ import annotations

from . import bots
from .resolve import IpResolver

FIXES = {
    "counted": "Nothing to fix: this visitor is counted toward {company}.",
    "attribution_suspect": "Confirm with {company} that {ip} is theirs; if it is a shared proxy, "
                           "remove it from their range so its traffic stops inflating their score.",
    "bot_user_agent": "The user agent matches an automation signature. If it is a real "
                      "browser, add an exception to bots.BOT_UA and a regression test.",
    "bot_filtered": "All traffic from this IP was filtered ({reasons}). If a real person is "
                    "behind it, review that rule with the sample events.",
    "not_seen": "No events from this IP. Check the tracking tag is installed on the pages "
                "they visited and the visit is inside the 28-day window.",
    "vpn_or_hosting": "The visitor came through a VPN or cloud network, which is shared by "
                      "many companies, so it is never attributed. Expected behaviour.",
    "consumer_isp": "Home broadband IPs are not attributed to companies. Expected behaviour.",
    "unknown_range": "The IP is in no known range. If the customer owns it, add the range "
                     "to data/ip_ranges.csv and re-run the day.",
}


def diagnose_ip(conn, resolver: IpResolver, ip: str, user_agent: str | None = None) -> dict:
    r = resolver.resolve(ip)
    if r.kind == "invalid":
        return {"root_cause": "invalid_ip", "resolution": r.__dict__, "findings": [r.reason]}

    history = conn.execute(
        """SELECT count(*) AS events,
                  count(*) FILTER (WHERE e.is_bot) AS bot_events,
                  coalesce(array_remove(array_agg(DISTINCT e.bot_reason), NULL), '{}') AS bot_reasons,
                  max(e.ts) AS last_seen
           FROM raw_events r JOIN resolved_events e USING (event_id)
           WHERE r.ip = %s""",
        (ip,),
    ).fetchone()
    findings = [r.reason]

    if r.kind == "hosting":
        cause = "vpn_or_hosting"
    elif r.kind == "isp":
        cause = "consumer_isp"
    elif r.kind == "unknown":
        cause = "unknown_range"
    elif user_agent is not None and bots.ua_reason(user_agent):
        cause = "bot_user_agent"
        findings.append("reported user agent looks automated")
    elif history["events"] == 0:
        cause = "not_seen"
    elif history["bot_events"] == history["events"]:
        cause = "bot_filtered"
        findings.append(f"all {history['events']} events filtered as bots")
    else:
        suspect = conn.execute(
            """SELECT detail FROM attribution_alerts
               WHERE company_domain = %s AND alert = 'single_ip_dominance'
                 AND evidence->>'ip' = %s
               ORDER BY as_of DESC LIMIT 1""",
            (r.company_domain, ip),
        ).fetchone()
        cause = "attribution_suspect" if suspect else "counted"
        if suspect:
            findings.append(suspect["detail"])

    fix = FIXES[cause].format(company=r.company_name, ip=ip,
                              reasons=", ".join(history["bot_reasons"]) or "-")
    return {
        "root_cause": cause,
        "fix": fix,
        "resolution": r.__dict__,
        "history": history,
        "findings": findings,
        "counted_for_intent": cause in ("counted", "attribution_suspect"),
    }


def domain_audit(conn, resolver: IpResolver, domain: str) -> dict | None:
    """Everything support needs for "are we attributing this company correctly?"."""
    ranges = resolver.ranges_for(domain)
    traffic = conn.execute(
        """SELECT count(*) AS events,
                  count(*) FILTER (WHERE NOT e.is_bot) AS human_events,
                  count(DISTINCT r.ip) FILTER (WHERE NOT e.is_bot) AS human_ips,
                  min(e.day) AS first_day, max(e.day) AS last_day
           FROM resolved_events e JOIN raw_events r USING (event_id)
           WHERE e.company_domain = %s""",
        (domain,),
    ).fetchone()
    if not ranges and traffic["events"] == 0:
        return None

    bot_reasons = conn.execute(
        """SELECT bot_reason, count(*) AS events FROM resolved_events
           WHERE company_domain = %s AND is_bot GROUP BY bot_reason ORDER BY events DESC""",
        (domain,),
    ).fetchall()
    top_ips = conn.execute(
        """SELECT r.ip, count(*) AS events,
                  count(*) FILTER (WHERE e.is_bot) AS bot_events,
                  round(count(*) FILTER (WHERE NOT e.is_bot)::numeric
                        / nullif(sum(count(*) FILTER (WHERE NOT e.is_bot)) OVER (), 0), 2)
                    AS share_of_human
           FROM resolved_events e JOIN raw_events r USING (event_id)
           WHERE e.company_domain = %s
           GROUP BY r.ip ORDER BY events DESC, r.ip LIMIT 5""",
        (domain,),
    ).fetchall()
    alerts = conn.execute(
        """SELECT as_of, alert, severity, detail FROM attribution_alerts
           WHERE company_domain = %s
             AND as_of = (SELECT max(as_of) FROM attribution_alerts)""",
        (domain,),
    ).fetchall()
    intent = conn.execute(
        "SELECT intent_score, intent_rank, recommended_action, summary FROM account_intent "
        "WHERE company_domain = %s", (domain,),
    ).fetchone()

    verdict = []
    if not ranges:
        verdict.append("traffic is attributed to this domain but no range is registered for it")
    if traffic["events"] == 0:
        verdict.append("ranges are registered but no traffic has been seen from them")
    verdict += [a["detail"] for a in alerts]
    if not verdict:
        verdict.append("attribution looks healthy")

    return {"domain": domain, "ranges": ranges, "traffic": traffic,
            "bot_reasons": bot_reasons, "top_ips": top_ips, "alerts": alerts,
            "intent": intent, "verdict": verdict}
