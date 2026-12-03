-- ============================================================
-- ForgeObserver — Migration 006: Phase 6 prompt versioning
-- ============================================================
-- Idempotent — safe to run multiple times.
--
-- prompt_versions already exists from schema.sql. This migration:
--   * adds a per-name sequence number (version_seq) used for ordering and lineage
--   * adds variables / description columns
--   * makes registration content-addressed: one row per (project, name, content_hash)
--   * indexes the trace -> prompt version join used by the comparison queries
--
-- spans.prompt_version stores the prompt version's UUID as text. The UUID is derived
-- deterministically from (project_id, name, content_hash), so the SDK can tag traces
-- before the registration request reaches the server.

ALTER TABLE prompt_versions ADD COLUMN IF NOT EXISTS version_seq INTEGER;
ALTER TABLE prompt_versions ADD COLUMN IF NOT EXISTS variables   JSONB NOT NULL DEFAULT '[]';
ALTER TABLE prompt_versions ADD COLUMN IF NOT EXISTS description TEXT;

-- Backfill sequence numbers for rows created before this migration.
UPDATE prompt_versions pv
   SET version_seq = r.rn
  FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY project_id, name
                                      ORDER BY created_at, id) AS rn
          FROM prompt_versions) r
 WHERE pv.id = r.id AND pv.version_seq IS NULL;

ALTER TABLE prompt_versions ALTER COLUMN version_seq SET NOT NULL;

-- Same content under the same name is the same version.
CREATE UNIQUE INDEX IF NOT EXISTS uq_prompt_versions_content
    ON prompt_versions (project_id, name, content_hash);

CREATE UNIQUE INDEX IF NOT EXISTS uq_prompt_versions_seq
    ON prompt_versions (project_id, name, version_seq);

CREATE INDEX IF NOT EXISTS idx_prompt_versions_project_name
    ON prompt_versions (project_id, name, version_seq DESC);

CREATE INDEX IF NOT EXISTS idx_prompt_versions_parent
    ON prompt_versions (parent_id) WHERE parent_id IS NOT NULL;

-- Comparison queries filter spans by (project, prompt_version) and a time window.
CREATE INDEX IF NOT EXISTS idx_spans_prompt_version
    ON spans (project_id, prompt_version, started_at DESC)
    WHERE prompt_version IS NOT NULL;

INSERT INTO schema_migrations (version) VALUES ('006_phase6_prompts')
ON CONFLICT DO NOTHING;

ANALYZE prompt_versions;
