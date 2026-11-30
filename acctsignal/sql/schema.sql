-- Raw clickstream, one row per page view, exactly as ingested.
CREATE TABLE IF NOT EXISTS raw_events (
    event_id    TEXT PRIMARY KEY,
    ts          TIMESTAMP NOT NULL,
    day         DATE GENERATED ALWAYS AS (ts::date) STORED,
    ip          TEXT NOT NULL,
    user_agent  TEXT,
    url         TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'batch'     -- batch | live (POST /events)
);
ALTER TABLE raw_events ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'batch';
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
    alerts           TEXT[] NOT NULL DEFAULT '{}',
    summary          TEXT,
    keywords         TEXT[],
    recommended_action TEXT
);
-- Migration for databases created before the alerts column existed.
ALTER TABLE account_intent ADD COLUMN IF NOT EXISTS alerts TEXT[] NOT NULL DEFAULT '{}';

-- One row per account per scored day, so score trends survive the nightly rebuild.
CREATE TABLE IF NOT EXISTS account_intent_history (
    as_of              DATE NOT NULL,
    company_domain     TEXT NOT NULL,
    intent_score       INT NOT NULL,
    intent_rank        INT NOT NULL,
    surge_ratio        NUMERIC(6, 2),
    recommended_action TEXT,
    PRIMARY KEY (as_of, company_domain)
);

-- Accounts whose attribution looks wrong, raised before a customer reports it.
CREATE TABLE IF NOT EXISTS attribution_alerts (
    as_of          DATE NOT NULL,
    company_domain TEXT NOT NULL,
    company_name   TEXT NOT NULL,
    alert          TEXT NOT NULL,        -- single_ip_dominance | high_bot_share
    severity       TEXT NOT NULL,        -- warn | info
    evidence       JSONB NOT NULL,
    detail         TEXT NOT NULL,
    PRIMARY KEY (as_of, company_domain, alert)
);

-- Top-5 lookalike accounts by topic mix (cosine similarity), rebuilt on every run.
CREATE TABLE IF NOT EXISTS account_similarity (
    company_domain TEXT NOT NULL,
    similar_domain TEXT NOT NULL,
    cosine         NUMERIC(4, 3) NOT NULL,
    rank           INT NOT NULL,
    PRIMARY KEY (company_domain, similar_domain)
);

-- Run log: every pipeline step, success or failure.
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id          BIGSERIAL PRIMARY KEY,
    day         DATE NOT NULL,
    step        TEXT NOT NULL,
    status      TEXT NOT NULL,           -- success | failed
    rows        INT,
    duration_ms INT NOT NULL,
    error       TEXT,
    details     JSONB,
    finished_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS pipeline_runs_step ON pipeline_runs (step, finished_at DESC);
