-- ============================================================
-- ForgeObserver — Migration 002: Phase 2 indexes
-- ============================================================
-- Adds indexes that make metrics_hourly queries fast.
-- Idempotent — safe to run multiple times.

-- Composite index for the most common query pattern:
-- WHERE project_id = ? AND hour_bucket >= ? AND model = ''
CREATE INDEX IF NOT EXISTS idx_metrics_hourly_project_model_bucket
    ON metrics_hourly (project_id, model, hour_bucket DESC);

-- Index for model breakdown queries (model != '')
CREATE INDEX IF NOT EXISTS idx_metrics_hourly_model_lookup
    ON metrics_hourly (project_id, hour_bucket DESC)
    WHERE model != '';

-- Index for trend queries (wide window scans)
CREATE INDEX IF NOT EXISTS idx_metrics_hourly_bucket_desc
    ON metrics_hourly (hour_bucket DESC)
    WHERE model = '';

-- Traces table: project+time for list queries
CREATE INDEX IF NOT EXISTS idx_traces_project_started
    ON traces (project_id, started_at DESC);

-- Traces table: status filter
CREATE INDEX IF NOT EXISTS idx_traces_status
    ON traces (project_id, status)
    WHERE status != 'ok';

-- Record migration
INSERT INTO schema_migrations (version) VALUES ('002_phase2_indexes')
ON CONFLICT DO NOTHING;

-- Analyze updated tables so planner uses new indexes immediately
ANALYZE metrics_hourly;
ANALYZE traces;
