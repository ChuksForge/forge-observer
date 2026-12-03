-- ============================================================
-- ForgeObserver — Migration 008: Phase 8 multi-tenancy, API keys, usage, billing
-- ============================================================
-- Idempotent. Apply after 001-007 as the OWNER role (the role that owns the tables).
--
-- Tenancy model
--   * organizations own projects. projects.key is the globally unique identifier stored in the
--     project_id column of every data table (spans, prompts, cache, ...), so existing data and
--     queries keep working. The server derives it from the API key; clients cannot choose it.
--   * Row-level security on every table enforces isolation for the API role `forge_app`.
--     Policies resolve visibility through `projects`, which is itself filtered by the session
--     setting app.org_id (set per connection by the API). With no setting, nothing is visible.
--   * Owners and superusers bypass RLS. Workers and ingest connect as the owner (trusted, cross
--     tenant by design). Only the API connects as forge_app. See docs/runbooks/tenancy.md.

-- ── Organizations ────────────────────────────────────────────
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS plan                   VARCHAR(32) NOT NULL DEFAULT 'free';
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS plan_status            VARCHAR(32);
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS clerk_org_id           VARCHAR(128);
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS stripe_customer_id     VARCHAR(128);
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS stripe_subscription_id VARCHAR(128);

CREATE UNIQUE INDEX IF NOT EXISTS uq_organizations_clerk
    ON organizations (clerk_org_id) WHERE clerk_org_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_organizations_stripe_customer
    ON organizations (stripe_customer_id) WHERE stripe_customer_id IS NOT NULL;

-- Existing single-tenant installs were unmetered: keep the default org unlimited, once.
-- plan_status 'manual' means billing events never change this org's plan.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = '008_phase8_tenancy') THEN
        UPDATE organizations SET plan = 'enterprise', plan_status = 'manual'
         WHERE id = '00000000-0000-0000-0000-000000000001';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS organization_members (
    org_id      UUID         NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    user_id     VARCHAR(128) NOT NULL,
    role        VARCHAR(16)  NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member')),
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (org_id, user_id)
);

-- ── Projects: globally unique data key ───────────────────────
ALTER TABLE projects ADD COLUMN IF NOT EXISTS key VARCHAR(128);

-- Legacy data used the slug as project_id.
UPDATE projects SET key = slug WHERE key IS NULL;

-- Any project_id found in data without a project row becomes a project of the default org,
-- so no existing data becomes invisible once RLS is on. (One-time scan: can be slow on a very
-- large spans table.)
INSERT INTO projects (org_id, name, slug, key)
SELECT '00000000-0000-0000-0000-000000000001', pid,
       left(regexp_replace(lower(pid), '[^a-z0-9]+', '-', 'g'), 100) || '-' || left(md5(pid), 6), pid
  FROM (SELECT project_id AS pid FROM spans
        UNION SELECT project_id FROM traces
        UNION SELECT project_id FROM metrics_hourly
        UNION SELECT project_id FROM prompt_versions
        UNION SELECT project_id FROM eval_suites
        UNION SELECT project_id FROM eval_runs
        UNION SELECT project_id FROM alert_rules
        UNION SELECT project_id FROM alert_incidents
        UNION SELECT project_id FROM llm_cache) found
 WHERE pid NOT IN (SELECT key FROM projects WHERE key IS NOT NULL)
ON CONFLICT DO NOTHING;

ALTER TABLE projects ALTER COLUMN key SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_projects_key ON projects (key);
CREATE INDEX IF NOT EXISTS idx_projects_org ON projects (org_id);

-- ── API keys ─────────────────────────────────────────────────
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS scopes     TEXT[]       NOT NULL DEFAULT ARRAY['ingest', 'api'];
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS created_by VARCHAR(128);
CREATE UNIQUE INDEX IF NOT EXISTS uq_api_keys_hash ON api_keys (key_hash);
COMMENT ON COLUMN api_keys.key_hash IS 'sha256 hex of the raw key (keys are 256-bit random, so no slow hash is needed)';

-- ── Usage metering ───────────────────────────────────────────
CREATE TABLE IF NOT EXISTS usage_monthly (
    org_id      UUID        NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    period      CHAR(6)     NOT NULL,                 -- YYYYMM (UTC)
    traces      BIGINT      NOT NULL DEFAULT 0,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (org_id, period)
);

-- ── Stripe webhook idempotency ───────────────────────────────
CREATE TABLE IF NOT EXISTS stripe_events (
    id           VARCHAR(128) PRIMARY KEY,
    type         VARCHAR(128) NOT NULL,
    received_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- ── Dashboard indexes (guardrail and cache annotations on spans) ─
CREATE INDEX IF NOT EXISTS idx_spans_guardrails ON spans (project_id, started_at DESC) WHERE metadata ? 'guardrails';
CREATE INDEX IF NOT EXISTS idx_spans_cache      ON spans (project_id, started_at DESC) WHERE metadata ? 'cache';

-- ── Application role ─────────────────────────────────────────
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'forge_app') THEN
        CREATE ROLE forge_app NOLOGIN;
    END IF;
END $$;
-- Give it a password and LOGIN separately (never in a migration): `make db-app-role`.

GRANT USAGE ON SCHEMA public TO forge_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO forge_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO forge_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO forge_app;
REVOKE ALL ON stripe_events FROM forge_app;          -- only reachable through the functions below
REVOKE ALL ON schema_migrations FROM forge_app;

CREATE OR REPLACE FUNCTION forge_current_org() RETURNS uuid
LANGUAGE sql STABLE AS $$ SELECT nullif(current_setting('app.org_id', true), '')::uuid $$;
GRANT EXECUTE ON FUNCTION forge_current_org() TO forge_app;

-- ── Row-level security ───────────────────────────────────────
-- `projects` is filtered by the session org; every other policy goes through `projects`.
ALTER TABLE projects ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON projects;
CREATE POLICY tenant_isolation ON projects
    USING (org_id = forge_current_org()) WITH CHECK (org_id = forge_current_org());

ALTER TABLE organizations ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON organizations;
CREATE POLICY tenant_isolation ON organizations
    USING (id = forge_current_org()) WITH CHECK (id = forge_current_org());

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['organization_members', 'usage_monthly'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
        EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (org_id = forge_current_org()) '
                       'WITH CHECK (org_id = forge_current_org())', t);
    END LOOP;

    FOREACH t IN ARRAY ARRAY['spans', 'traces', 'metrics_hourly', 'prompt_versions', 'eval_suites',
                             'eval_runs', 'alert_rules', 'alert_incidents', 'llm_cache'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
        EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (project_id IN (SELECT key FROM projects)) '
                       'WITH CHECK (project_id IN (SELECT key FROM projects))', t);
    END LOOP;
END $$;

ALTER TABLE api_keys ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON api_keys;
CREATE POLICY tenant_isolation ON api_keys
    USING (project_id IN (SELECT id FROM projects)) WITH CHECK (project_id IN (SELECT id FROM projects));

-- Tables without a project_id reach their tenant through their parent row.
ALTER TABLE scoring_jobs ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON scoring_jobs;
CREATE POLICY tenant_isolation ON scoring_jobs
    USING (EXISTS (SELECT 1 FROM spans s WHERE s.span_id = scoring_jobs.span_id))
    WITH CHECK (EXISTS (SELECT 1 FROM spans s WHERE s.span_id = scoring_jobs.span_id));

ALTER TABLE eval_cases ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON eval_cases;
CREATE POLICY tenant_isolation ON eval_cases
    USING (EXISTS (SELECT 1 FROM eval_runs r WHERE r.id = eval_cases.run_id))
    WITH CHECK (EXISTS (SELECT 1 FROM eval_runs r WHERE r.id = eval_cases.run_id));

-- ── Pre-authentication functions ─────────────────────────────
-- Run as the owner (SECURITY DEFINER) so they can work before an organization is known. They
-- are the ONLY cross-tenant operations the API role can perform.

CREATE OR REPLACE FUNCTION forge_lookup_api_key(p_hash text)
RETURNS TABLE (r_key_id uuid, r_org_id uuid, r_project_id uuid, r_project_key text,
               r_plan text, r_scopes text[], r_expires_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    UPDATE api_keys SET last_used_at = now()
     WHERE key_hash = p_hash AND (last_used_at IS NULL OR last_used_at < now() - interval '10 minutes');
    RETURN QUERY
        SELECT k.id, p.org_id, p.id, p.key::text, o.plan::text, k.scopes, k.expires_at
          FROM api_keys k
          JOIN projects p ON p.id = k.project_id
          JOIN organizations o ON o.id = p.org_id
         WHERE k.key_hash = p_hash AND NOT k.revoked AND (k.expires_at IS NULL OR k.expires_at > now());
END $$;

CREATE OR REPLACE FUNCTION forge_resolve_clerk_org(p_clerk_org_id text, p_slug text, p_user_id text, p_role text)
RETURNS TABLE (r_org_id uuid, r_plan text, r_created boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_org uuid; v_plan text; v_created boolean := false; v_base text; v_slug text;
BEGIN
    SELECT id, plan INTO v_org, v_plan FROM organizations WHERE clerk_org_id = p_clerk_org_id;
    IF v_org IS NULL THEN
        v_base := trim(both '-' FROM left(regexp_replace(lower(coalesce(nullif(p_slug, ''), p_clerk_org_id)),
                                                          '[^a-z0-9]+', '-', 'g'), 100));
        IF v_base = '' THEN v_base := 'org'; END IF;
        v_slug := v_base || '-' || left(md5(p_clerk_org_id), 6);
        INSERT INTO organizations (name, slug, clerk_org_id)
        VALUES (coalesce(nullif(p_slug, ''), p_clerk_org_id), v_slug, p_clerk_org_id)
        ON CONFLICT (clerk_org_id) WHERE clerk_org_id IS NOT NULL DO NOTHING
        RETURNING id, plan INTO v_org, v_plan;
        IF v_org IS NULL THEN           -- lost a race with a concurrent first request
            SELECT id, plan INTO v_org, v_plan FROM organizations WHERE clerk_org_id = p_clerk_org_id;
        ELSE
            v_created := true;
            INSERT INTO projects (org_id, name, slug, key)
            VALUES (v_org, 'Default', 'default', v_slug || '_default') ON CONFLICT DO NOTHING;
        END IF;
    END IF;
    INSERT INTO organization_members (org_id, user_id, role)
    VALUES (v_org, p_user_id, CASE WHEN p_role = 'admin' THEN 'admin' ELSE 'member' END)
    ON CONFLICT (org_id, user_id) DO UPDATE SET role = EXCLUDED.role
        WHERE organization_members.role IS DISTINCT FROM EXCLUDED.role;
    RETURN QUERY SELECT v_org, v_plan, v_created;
END $$;

CREATE OR REPLACE FUNCTION forge_apply_plan_change(p_org_id uuid, p_customer_id text, p_plan text,
                                                   p_status text, p_subscription_id text)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE v uuid;
BEGIN
    UPDATE organizations
       SET plan = p_plan, plan_status = p_status,
           stripe_customer_id     = COALESCE(p_customer_id, stripe_customer_id),
           stripe_subscription_id = COALESCE(p_subscription_id, stripe_subscription_id),
           updated_at = now()
     WHERE (id = p_org_id OR (p_org_id IS NULL AND p_customer_id IS NOT NULL AND stripe_customer_id = p_customer_id))
       AND plan_status IS DISTINCT FROM 'manual'
    RETURNING id INTO v;
    RETURN v;
END $$;

CREATE OR REPLACE FUNCTION forge_org_key_hashes(p_org_id uuid) RETURNS SETOF text
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT k.key_hash::text FROM api_keys k JOIN projects p ON p.id = k.project_id WHERE p.org_id = p_org_id
$$;

CREATE OR REPLACE FUNCTION forge_record_stripe_event(p_id text, p_type text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    INSERT INTO stripe_events (id, type) VALUES (p_id, p_type) ON CONFLICT DO NOTHING;
    RETURN FOUND;
END $$;

CREATE OR REPLACE FUNCTION forge_org_by_customer(p_customer_id text) RETURNS uuid
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT id FROM organizations WHERE stripe_customer_id = p_customer_id
$$;

REVOKE EXECUTE ON FUNCTION forge_lookup_api_key(text), forge_resolve_clerk_org(text, text, text, text),
    forge_apply_plan_change(uuid, text, text, text, text), forge_org_key_hashes(uuid),
    forge_record_stripe_event(text, text), forge_org_by_customer(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION forge_lookup_api_key(text), forge_resolve_clerk_org(text, text, text, text),
    forge_apply_plan_change(uuid, text, text, text, text), forge_org_key_hashes(uuid),
    forge_record_stripe_event(text, text), forge_org_by_customer(text) TO forge_app;

INSERT INTO schema_migrations (version) VALUES ('008_phase8_tenancy') ON CONFLICT DO NOTHING;
