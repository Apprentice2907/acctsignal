-- Lookalike accounts as of %(as_of)s: cosine similarity between accounts' topic mixes
-- (human page views per topic over 28 days). Sales uses it to find accounts that
-- behave like the ones already in market. Top 5 per account.
WITH mix AS (
    SELECT company_domain, topic, count(*)::float8 AS n
    FROM resolved_events
    WHERE NOT is_bot AND company_domain IS NOT NULL AND topic <> 'other'
      AND day BETWEEN %(as_of)s::date - 27 AND %(as_of)s::date
    GROUP BY company_domain, topic
),
norms AS (
    SELECT company_domain, sqrt(sum(n * n)) AS norm FROM mix GROUP BY company_domain
),
pairs AS (
    SELECT a.company_domain, b.company_domain AS similar_domain,
           sum(a.n * b.n) / (na.norm * nb.norm) AS cosine
    FROM mix a
    JOIN mix b ON b.topic = a.topic AND b.company_domain <> a.company_domain
    JOIN norms na ON na.company_domain = a.company_domain
    JOIN norms nb ON nb.company_domain = b.company_domain
    GROUP BY a.company_domain, b.company_domain, na.norm, nb.norm
)
SELECT company_domain, similar_domain, round(cosine::numeric, 3) AS cosine, rank
FROM (
    SELECT p.*, row_number() OVER (PARTITION BY company_domain
                                   ORDER BY cosine DESC, similar_domain) AS rank
    FROM pairs p
) ranked
WHERE rank <= 5
ORDER BY company_domain, rank;
