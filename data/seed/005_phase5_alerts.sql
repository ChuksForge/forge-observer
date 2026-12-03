-- ============================================================
-- ForgeObserver — Migration 005: Phase 5 alerting engine
-- ============================================================
-- Idempotent — safe to run multiple times.

-- ── alert_rules ──────────────────────────────────────────────
ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS mode              VARCHAR(20) NOT NULL DEFAULT 'absolute';
ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS severity          VARCHAR(16) NOT NULL DEFAULT 'warning';
ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS min_samples       INTEGER     NOT NULL DEFAULT 5;
ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS cooldown_secs     INTEGER     NOT NULL DEFAULT 300;
ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS notify_on_resolve BOOLEAN     NOT NULL DEFAULT TRUE;
ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW();

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'alert_rules_operator_chk') THEN
        ALTER TABLE alert_rules ADD CONSTRAINT alert_rules_operator_chk
            CHECK (operator IN ('gt', 'gte', 'lt', 'lte', 'eq')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'alert_rules_mode_chk') THEN
        ALTER TABLE alert_rules ADD CONSTRAINT alert_rules_mode_chk
            CHECK (mode IN ('absolute', 'relative_change'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'alert_rules_severity_chk') THEN
        ALTER TABLE alert_rules ADD CONSTRAINT alert_rules_severity_chk
            CHECK (severity IN ('info', 'warning', 'critical'));
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_alert_rules_active
    ON alert_rules (project_id) WHERE active;

-- ── alert_incidents ──────────────────────────────────────────
-- Rule fields are snapshotted on the incident so history stays meaningful after a
-- rule is edited.
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS severity                       VARCHAR(16)   NOT NULL DEFAULT 'warning';
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS rule_name                      VARCHAR(256);
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS metric                         VARCHAR(128);
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS operator                       VARCHAR(8);
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS mode                           VARCHAR(20)   NOT NULL DEFAULT 'absolute';
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS peak_value                     DECIMAL(12, 6);
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS last_value                     DECIMAL(12, 6);
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS last_evaluated_at              TIMESTAMPTZ;
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS resolved_by                    VARCHAR(16);
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS notification_attempts          INTEGER       NOT NULL DEFAULT 0;
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS notification_error             TEXT;
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS resolve_notified               BOOLEAN       NOT NULL DEFAULT FALSE;
ALTER TABLE alert_incidents ADD COLUMN IF NOT EXISTS resolve_notification_attempts  INTEGER       NOT NULL DEFAULT 0;

-- Close duplicate open incidents (keep the newest per rule) so the unique index can be built.
UPDATE alert_incidents
   SET resolved_at = NOW(), resolved_by = 'migration'
 WHERE resolved_at IS NULL
   AND id NOT IN (SELECT DISTINCT ON (rule_id) id
                    FROM alert_incidents
                   WHERE resolved_at IS NULL
                   ORDER BY rule_id, fired_at DESC);

-- At most one open incident per rule. This is what makes concurrent evaluators safe.
CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_incidents_one_open_per_rule
    ON alert_incidents (rule_id) WHERE resolved_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_alert_incidents_project_fired
    ON alert_incidents (project_id, fired_at DESC);

CREATE INDEX IF NOT EXISTS idx_alert_incidents_unsent
    ON alert_incidents (fired_at) WHERE notification_sent = FALSE;

-- ── Repair: scores recorded when no detector actually produced one ──────────
-- Before this release the scoring pipeline stored hallucination_score = 0.0 when no
-- detector ran, and an invented 0.5 when the judge call failed. Both corrupt
-- hallucination_rate. Reset those spans to unscored so they are scored properly.
UPDATE spans
   SET hallucination_score = NULL, scored_at = NULL
 WHERE span_id IN (SELECT span_id FROM scoring_jobs
                    WHERE detectors_run = 0 OR reasoning LIKE '%Judge error:%');

DELETE FROM scoring_jobs
 WHERE detectors_run = 0 OR reasoning LIKE '%Judge error:%';

INSERT INTO schema_migrations (version) VALUES ('005_phase5_alerts')
ON CONFLICT DO NOTHING;

ANALYZE alert_rules;
ANALYZE alert_incidents;
