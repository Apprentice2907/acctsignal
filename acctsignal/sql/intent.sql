-- Account intent as of %(as_of)s.
-- surge_ratio = average daily visits in the last 7 days / average over the last 28.
-- A ratio of 1.0 is normal; 2.0 means the account is visiting twice as much as usual.
-- Score formula is mirrored in acctsignal/scoring.py (keep the two in sync).
WITH daily AS (
    SELECT company_domain,
           max(company_name)                                    AS company_name,
           day,
           count(*)                                             AS visits,
           count(DISTINCT session_id)                           AS sessions,
           count(*) FILTER (WHERE topic = 'pricing')            AS pricing
    FROM resolved_events
    WHERE NOT is_bot
      AND company_domain IS NOT NULL
      AND day BETWEEN %(as_of)s::date - 27 AND %(as_of)s::date
    GROUP BY company_domain, day
),
windowed AS (
    SELECT d.*,
           sum(visits)   OVER w7  AS visits_7d,
           sum(sessions) OVER w7  AS sessions_7d,
           sum(pricing)  OVER w7  AS pricing_7d,
           sum(visits)   OVER (PARTITION BY company_domain) AS visits_28d,
           row_number()  OVER (PARTITION BY company_domain ORDER BY day DESC) AS rn
    FROM daily d
    WINDOW w7 AS (PARTITION BY company_domain ORDER BY day
                  RANGE BETWEEN INTERVAL '6 days' PRECEDING AND CURRENT ROW)
),
latest AS (
    -- The latest day an account was seen. If that day is older than as_of, its 7-day
    -- window is stale, so zero it out instead of reporting old activity as current.
    SELECT company_domain, company_name,
           CASE WHEN day > %(as_of)s::date - 7 THEN visits_7d   ELSE 0 END AS visits_7d,
           CASE WHEN day > %(as_of)s::date - 7 THEN sessions_7d ELSE 0 END AS sessions_7d,
           CASE WHEN day > %(as_of)s::date - 7 THEN pricing_7d  ELSE 0 END AS pricing_7d,
           visits_28d
    FROM windowed
    WHERE rn = 1
),
topics AS (
    SELECT company_domain,
           array_agg(topic ORDER BY n DESC, topic) AS top_topics
    FROM (
        SELECT company_domain, topic, count(*) AS n,
               rank() OVER (PARTITION BY company_domain ORDER BY count(*) DESC, topic) AS r
        FROM resolved_events
        WHERE NOT is_bot AND company_domain IS NOT NULL
          AND day > %(as_of)s::date - 7 AND day <= %(as_of)s::date
          AND topic <> 'other'
        GROUP BY company_domain, topic
    ) t
    WHERE r <= 3
    GROUP BY company_domain
),
scored AS (
    SELECT l.*,
           round((l.visits_7d / 7.0) / nullif(l.visits_28d / 28.0, 0), 2) AS surge_ratio
    FROM latest l
)
SELECT s.company_domain,
       s.company_name,
       %(as_of)s::date                     AS as_of,
       s.visits_7d, s.visits_28d, s.sessions_7d, s.pricing_7d,
       s.surge_ratio,
       sc.intent_score,
       dense_rank() OVER (ORDER BY sc.intent_score DESC) AS intent_rank,
       coalesce(t.top_topics, ARRAY[]::text[]) AS top_topics
FROM scored s
CROSS JOIN LATERAL (
    -- v2 (see scoring.py): surge above normal, pricing share of views, session breadth.
    SELECT round(100 * (
               0.5 * greatest(0, least((coalesce(s.surge_ratio, 0) - 1) / 2.0, 1))
             + 0.3 * least(coalesce(s.pricing_7d::numeric / nullif(s.visits_7d, 0), 0) / 0.3, 1)
             + 0.2 * least(s.sessions_7d / 50.0, 1)
           ))::int AS intent_score
) sc
LEFT JOIN topics t USING (company_domain)
ORDER BY intent_rank, s.company_domain;
