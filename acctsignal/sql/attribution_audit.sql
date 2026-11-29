-- Attribution audit as of %(as_of)s, over the last 7 days.
-- Raises alerts on accounts whose numbers are likely wrong, before a customer reports it.
--   single_ip_dominance  one IP sent most of an account's *human* traffic. Real companies
--                        have many employees; this is usually a shared proxy, a partner's
--                        egress or a wrongly registered range. Sales should not act on it.
--   high_bot_share       most of the account's traffic was filtered as bots, so its counts
--                        will look low in the product. Explains the ticket before it arrives.
WITH ev AS (
    SELECT e.company_domain, e.company_name, r.ip, e.is_bot, e.bot_reason
    FROM resolved_events e
    JOIN raw_events r USING (event_id)
    WHERE e.company_domain IS NOT NULL
      AND e.day > %(as_of)s::date - 7 AND e.day <= %(as_of)s::date
),
acct AS (
    SELECT company_domain,
           max(company_name)                    AS company_name,
           count(*)                             AS total,
           count(*) FILTER (WHERE is_bot)       AS bots,
           count(*) FILTER (WHERE NOT is_bot)   AS humans,
           count(DISTINCT ip) FILTER (WHERE NOT is_bot) AS human_ips
    FROM ev
    GROUP BY company_domain
),
top_ip AS (
    SELECT DISTINCT ON (company_domain) company_domain, ip, count(*) AS n
    FROM ev
    WHERE NOT is_bot
    GROUP BY company_domain, ip
    ORDER BY company_domain, count(*) DESC, ip
),
top_reason AS (
    SELECT DISTINCT ON (company_domain) company_domain, bot_reason, count(*) AS n
    FROM ev
    WHERE is_bot
    GROUP BY company_domain, bot_reason
    ORDER BY company_domain, count(*) DESC, bot_reason
)
SELECT a.company_domain, a.company_name,
       'single_ip_dominance' AS alert, 'warn' AS severity,
       jsonb_build_object('ip', t.ip, 'ip_events', t.n, 'human_events', a.humans,
                          'human_ips', a.human_ips,
                          'share', round(t.n::numeric / a.humans, 2)) AS evidence,
       format('%%s sent %%s%%%% of human traffic (%%s of %%s events, %%s IPs in total); '
              'check for a shared proxy or a wrongly registered range before outreach',
              t.ip, round(100.0 * t.n / a.humans), t.n, a.humans, a.human_ips) AS detail
FROM acct a JOIN top_ip t USING (company_domain)
WHERE a.humans >= 30 AND t.n::numeric / a.humans > 0.5
UNION ALL
SELECT a.company_domain, a.company_name,
       'high_bot_share', 'info',
       jsonb_build_object('bot_events', a.bots, 'total_events', a.total,
                          'share', round(a.bots::numeric / a.total, 2),
                          'top_reason', r.bot_reason),
       format('%%s%%%% of traffic filtered as bots (mostly %%s); counts in the product will '
              'look lower than the customer''s raw logs',
              round(100.0 * a.bots / a.total), r.bot_reason)
FROM acct a JOIN top_reason r USING (company_domain)
WHERE a.total >= 50 AND a.bots::numeric / a.total > 0.5
ORDER BY company_domain, alert;
