-- ============================================================
-- ForgeObserver — Migration 003: Phase 3 hallucination scoring
-- ============================================================
-- Adds scoring_jobs table and supporting indexes.
-- Idempotent — safe to run multiple times.

-- scoring_jobs: stores full hallucination scoring detail per span.
-- spans.hallucination_score is the denormalized summary (fast reads).
-- scoring_jobs stores reasoning, flagged_claims, and per-detector detail.
CREATE TABLE IF NOT EXISTS scoring_jobs (
    span_id          VARCHAR(36) PRIMARY KEY REFERENCES spans(span_id) ON DELETE CASCADE,
    score            DECIMAL(5, 4)   NOT NULL,
    severity         VARCHAR(16)     NOT NULL DEFAULT 'low',
    reasoning        TEXT,
    flagged_claims   JSONB           NOT NULL DEFAULT '[]',
    detector_scores  JSONB           NOT NULL DEFAULT '{}',
    detectors_run    INTEGER         NOT NULL DEFAULT 0,
    total_latency_ms INTEGER         NOT NULL DEFAULT 0,
    error            TEXT,
    scored_at        TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

-- Index for dashboard: high-severity spans across a project
CREATE INDEX IF NOT EXISTS idx_scoring_jobs_severity
    ON scoring_jobs (severity, scored_at DESC)
    WHERE severity IN ('high', 'critical');

-- Index for "unscored spans" query in pipeline
-- (spans table, not scoring_jobs — scoring_jobs is indexed by PRIMARY KEY)
CREATE INDEX IF NOT EXISTS idx_spans_unscored
    ON spans (started_at DESC)
    WHERE hallucination_score IS NULL
      AND response IS NOT NULL
      AND response != ''
      AND status != 'error';

-- Record migration
INSERT INTO schema_migrations (version) VALUES ('003_phase3_scoring')
ON CONFLICT DO NOTHING;

ANALYZE scoring_jobs;
