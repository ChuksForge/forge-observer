-- ============================================================
-- ForgeObserver — Migration 009: Phase 9 operations
-- ============================================================
-- Idempotent. Lets the restricted API role check which migrations are applied, so the API's
-- readiness probe can refuse traffic until the schema it was built for exists. (forge_app cannot
-- read schema_migrations directly: migration 008 revokes it.)

CREATE OR REPLACE FUNCTION forge_schema_applied(p_version text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version = p_version)
$$;

REVOKE EXECUTE ON FUNCTION forge_schema_applied(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION forge_schema_applied(text) TO forge_app;

INSERT INTO schema_migrations (version) VALUES ('009_phase9_ops') ON CONFLICT DO NOTHING;
