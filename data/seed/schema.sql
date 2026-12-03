-- ============================================================
-- ForgeObserver — Phase 1 Database Schema
-- PostgreSQL 15+
-- ============================================================
-- Run order: this file is idempotent (CREATE IF NOT EXISTS everywhere)
-- Apply: psql $DATABASE_URL -f schema.sql

-- ── Extensions ───────────────────────────────────────────────
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pg_trgm";    -- for prompt text search
-- CREATE EXTENSION IF NOT EXISTS "vector";  -- pgvector — enable in Phase 7 (caching)

-- ── Organizations (multi-tenant shell — Phase 8 fills this out) ──
CREATE TABLE IF NOT EXISTS organizations (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    name        VARCHAR(256) NOT NULL,
    slug        VARCHAR(128) UNIQUE NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO organizations (id, name, slug)
VALUES ('00000000-0000-0000-0000-000000000001', 'Default Org', 'default')
ON CONFLICT (slug) DO NOTHING;

-- ── Projects ─────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS projects (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    org_id          UUID NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    name            VARCHAR(128) NOT NULL,
    slug            VARCHAR(128) NOT NULL,
    api_key_hash    VARCHAR(256),           -- bcrypt hash of API key
    description     TEXT,
    metadata        JSONB NOT NULL DEFAULT '{}',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(org_id, slug)
);

-- Seed a default project for Phase 1 local dev
INSERT INTO projects (id, org_id, name, slug)
VALUES (
    '00000000-0000-0000-0000-000000000002',
    '00000000-0000-0000-0000-000000000001',
    'Default Project',
    'default'
) ON CONFLICT DO NOTHING;

-- ── API Keys ─────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS api_keys (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    project_id      UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    key_prefix      VARCHAR(16) NOT NULL,   -- e.g. "fobs_abc123" (shown to user)
    key_hash        VARCHAR(256) NOT NULL,  -- bcrypt hash (never stored plaintext)
    name            VARCHAR(128),
    last_used_at    TIMESTAMPTZ,
    expires_at      TIMESTAMPTZ,
    revoked         BOOLEAN NOT NULL DEFAULT FALSE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_api_keys_prefix ON api_keys (key_prefix);

-- ── Spans ─────────────────────────────────────────────────────
-- Core tracing table. High write volume — partitioned by month in production.
CREATE TABLE IF NOT EXISTS spans (
    -- Identity
    span_id             VARCHAR(36) PRIMARY KEY,
    trace_id            VARCHAR(36) NOT NULL,
    parent_span_id      VARCHAR(36),

    -- Scope
    project_id          VARCHAR(128) NOT NULL,
    name                VARCHAR(256) NOT NULL DEFAULT 'llm_call',
    kind                VARCHAR(32)  NOT NULL DEFAULT 'llm',
    status              VARCHAR(16)  NOT NULL DEFAULT 'ok',

    -- LLM specifics
    model               VARCHAR(128) NOT NULL DEFAULT '',
    provider            VARCHAR(64)  NOT NULL DEFAULT '',
    prompt              TEXT         NOT NULL DEFAULT '',
    response            TEXT         NOT NULL DEFAULT '',
    system_prompt       TEXT,

    -- Metrics
    latency_ms          INTEGER      NOT NULL DEFAULT 0,
    input_tokens        INTEGER      NOT NULL DEFAULT 0,
    output_tokens       INTEGER      NOT NULL DEFAULT 0,
    total_tokens        INTEGER      NOT NULL DEFAULT 0,
    cache_read_tokens   INTEGER,
    cache_write_tokens  INTEGER,
    cost_usd            DECIMAL(12, 8) NOT NULL DEFAULT 0,

    -- Optional enrichment
    prompt_version      VARCHAR(128),
    error               TEXT,
    metadata            JSONB        NOT NULL DEFAULT '{}',

    -- Quality scores (populated async by Phase 3 workers)
    hallucination_score DECIMAL(5, 4),
    relevance_score     DECIMAL(5, 4),
    toxicity_score      DECIMAL(5, 4),
    scored_at           TIMESTAMPTZ,

    -- Timestamps
    started_at          TIMESTAMPTZ  NOT NULL,
    ended_at            TIMESTAMPTZ,
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- Query patterns we need to support efficiently:
-- 1. Dashboard: spans by project, ordered by time (most common)
CREATE INDEX IF NOT EXISTS idx_spans_project_created
    ON spans (project_id, created_at DESC);

-- 2. Trace view: all spans in a trace
CREATE INDEX IF NOT EXISTS idx_spans_trace_id
    ON spans (trace_id);

-- 3. Model analytics: aggregate by model
CREATE INDEX IF NOT EXISTS idx_spans_model
    ON spans (model, created_at DESC);

-- 4. Status filtering: flagged spans
CREATE INDEX IF NOT EXISTS idx_spans_status
    ON spans (status, project_id);

-- 5. Hallucination filtering
CREATE INDEX IF NOT EXISTS idx_spans_hallucination
    ON spans (hallucination_score DESC NULLS LAST)
    WHERE hallucination_score IS NOT NULL;

-- 6. Prompt text search (trigram — slow to build, fast to query)
CREATE INDEX IF NOT EXISTS idx_spans_prompt_trgm
    ON spans USING gin (prompt gin_trgm_ops);

-- ── Traces (denormalized summary for fast dashboard queries) ──
-- Maintained by a trigger on spans INSERT/UPDATE
CREATE TABLE IF NOT EXISTS traces (
    trace_id        VARCHAR(36) PRIMARY KEY,
    project_id      VARCHAR(128) NOT NULL,
    root_span_id    VARCHAR(36),
    span_count      INTEGER      NOT NULL DEFAULT 1,
    total_latency_ms INTEGER     NOT NULL DEFAULT 0,
    total_tokens    INTEGER      NOT NULL DEFAULT 0,
    total_cost_usd  DECIMAL(12, 8) NOT NULL DEFAULT 0,
    status          VARCHAR(16)  NOT NULL DEFAULT 'ok',  -- worst span status
    model           VARCHAR(128),   -- root span model
    started_at      TIMESTAMPTZ  NOT NULL,
    ended_at        TIMESTAMPTZ,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_traces_project
    ON traces (project_id, created_at DESC);

-- ── Hourly metrics aggregation (for fast dashboard charts) ───
CREATE TABLE IF NOT EXISTS metrics_hourly (
    id              BIGSERIAL PRIMARY KEY,
    project_id      VARCHAR(128) NOT NULL,
    model           VARCHAR(128),
    hour_bucket     TIMESTAMPTZ  NOT NULL,  -- truncated to hour
    request_count   INTEGER      NOT NULL DEFAULT 0,
    error_count     INTEGER      NOT NULL DEFAULT 0,
    total_tokens    BIGINT       NOT NULL DEFAULT 0,
    total_cost_usd  DECIMAL(16, 8) NOT NULL DEFAULT 0,
    avg_latency_ms  INTEGER,
    p50_latency_ms  INTEGER,
    p95_latency_ms  INTEGER,
    p99_latency_ms  INTEGER,
    hallucination_rate DECIMAL(5, 4),
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE(project_id, model, hour_bucket)
);

CREATE INDEX IF NOT EXISTS idx_metrics_hourly_project_time
    ON metrics_hourly (project_id, hour_bucket DESC);

-- ── Prompt versions ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS prompt_versions (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    project_id      VARCHAR(128) NOT NULL,
    name            VARCHAR(256) NOT NULL,
    version         VARCHAR(64)  NOT NULL,
    content         TEXT         NOT NULL,
    content_hash    VARCHAR(64)  NOT NULL,  -- SHA-256
    parent_id       UUID REFERENCES prompt_versions(id),
    metadata        JSONB        NOT NULL DEFAULT '{}',
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE(project_id, name, version)
);

-- ── Evaluation suites and results ────────────────────────────
CREATE TABLE IF NOT EXISTS eval_suites (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    project_id      VARCHAR(128) NOT NULL,
    name            VARCHAR(256) NOT NULL,
    description     TEXT,
    dataset_path    VARCHAR(512),
    config          JSONB        NOT NULL DEFAULT '{}',
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS eval_runs (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    suite_id        UUID NOT NULL REFERENCES eval_suites(id) ON DELETE CASCADE,
    project_id      VARCHAR(128) NOT NULL,
    prompt_version  VARCHAR(128),
    status          VARCHAR(32)  NOT NULL DEFAULT 'pending',  -- pending|running|completed|failed
    total_cases     INTEGER      NOT NULL DEFAULT 0,
    passed_cases    INTEGER      NOT NULL DEFAULT 0,
    metrics         JSONB        NOT NULL DEFAULT '{}',
    regressions     JSONB        NOT NULL DEFAULT '[]',
    started_at      TIMESTAMPTZ,
    completed_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- ── Alert rules ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS alert_rules (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    project_id      VARCHAR(128) NOT NULL,
    name            VARCHAR(256) NOT NULL,
    metric          VARCHAR(128) NOT NULL,  -- e.g. "hallucination_rate"
    operator        VARCHAR(8)   NOT NULL,  -- gt, lt, gte, lte, eq
    threshold       DECIMAL(12, 6) NOT NULL,
    window_secs     INTEGER      NOT NULL DEFAULT 300,
    channel         VARCHAR(32)  NOT NULL DEFAULT 'slack',  -- slack|email|webhook
    channel_config  JSONB        NOT NULL DEFAULT '{}',
    active          BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS alert_incidents (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    rule_id         UUID NOT NULL REFERENCES alert_rules(id) ON DELETE CASCADE,
    project_id      VARCHAR(128) NOT NULL,
    metric_value    DECIMAL(12, 6),
    threshold       DECIMAL(12, 6),
    fired_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    resolved_at     TIMESTAMPTZ,
    notification_sent BOOLEAN    NOT NULL DEFAULT FALSE
);

-- ── Schema version tracking ──────────────────────────────────
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     VARCHAR(32) PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO schema_migrations (version) VALUES ('001_phase1_initial')
ON CONFLICT DO NOTHING;
