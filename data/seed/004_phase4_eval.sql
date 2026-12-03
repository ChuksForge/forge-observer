-- ============================================================
-- ForgeObserver — Migration 004: Phase 4 evaluation pipeline
-- ============================================================
-- Adds eval_cases (per-case results) and indexes for eval queries.
-- Idempotent — safe to run multiple times.

CREATE TABLE IF NOT EXISTS eval_cases (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    run_id          UUID NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
    case_id         VARCHAR(128) NOT NULL,
    passed          BOOLEAN NOT NULL DEFAULT FALSE,
    latency_ms      INTEGER NOT NULL DEFAULT 0,
    cost_usd        DECIMAL(12, 8) NOT NULL DEFAULT 0,
    accuracy        DECIMAL(5, 4),
    relevance       DECIMAL(5, 4),
    toxicity        DECIMAL(5, 4),
    actual_response TEXT,
    error           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, case_id)
);

CREATE INDEX IF NOT EXISTS idx_eval_cases_run
    ON eval_cases (run_id);

CREATE INDEX IF NOT EXISTS idx_eval_cases_failed
    ON eval_cases (run_id) WHERE passed = FALSE;

-- Regression lookup: latest completed run per suite
CREATE INDEX IF NOT EXISTS idx_eval_runs_suite_completed
    ON eval_runs (suite_id, completed_at DESC) WHERE status = 'completed';

CREATE INDEX IF NOT EXISTS idx_eval_runs_project_created
    ON eval_runs (project_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_eval_suites_project
    ON eval_suites (project_id, created_at DESC);

INSERT INTO schema_migrations (version) VALUES ('004_phase4_eval')
ON CONFLICT DO NOTHING;

ANALYZE eval_runs;
ANALYZE eval_cases;
