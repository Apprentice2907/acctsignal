-- Raw clickstream, one row per page view, exactly as ingested.
CREATE TABLE IF NOT EXISTS raw_events (
    event_id    TEXT PRIMARY KEY,
    ts          TIMESTAMP NOT NULL,
    day         DATE GENERATED ALWAYS AS (ts::date) STORED,
    ip          TEXT NOT NULL,
    user_agent  TEXT,
    url         TEXT NOT NULL,
    session_id  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS raw_events_day ON raw_events (day);

-- Same events after bot filtering and IP -> company resolution.
CREATE TABLE IF NOT EXISTS resolved_events (
    event_id        TEXT PRIMARY KEY REFERENCES raw_events (event_id) ON DELETE CASCADE,
    ts              TIMESTAMP NOT NULL,
    day             DATE GENERATED ALWAYS AS (ts::date) STORED,
    session_id      TEXT NOT NULL,
    url             TEXT NOT NULL,
    topic           TEXT NOT NULL,
    resolution_kind TEXT NOT NULL,      -- company | hosting | isp | unknown | invalid
    company_domain  TEXT,
    company_name    TEXT,
    confidence      REAL NOT NULL,
    is_bot          BOOLEAN NOT NULL,
    bot_reason      TEXT,
    CHECK ((resolution_kind = 'company') = (company_domain IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS resolved_events_acct_day ON resolved_events (company_domain, day);

-- Output of intent.sql, rebuilt on every run.
CREATE TABLE IF NOT EXISTS account_intent (
    company_domain   TEXT PRIMARY KEY,
    company_name     TEXT NOT NULL,
    as_of            DATE NOT NULL,
    visits_7d        INT NOT NULL,
    visits_28d       INT NOT NULL,
    sessions_7d      INT NOT NULL,
    pricing_7d       INT NOT NULL,
    surge_ratio      NUMERIC(6, 2),
    intent_score     INT NOT NULL,
    intent_rank      INT NOT NULL,
    top_topics       TEXT[] NOT NULL,
    summary          TEXT,
    keywords         TEXT[],
    recommended_action TEXT
);
