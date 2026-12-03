-- ============================================================
-- ForgeObserver — Migration 007: Phase 7 semantic cache
-- ============================================================
-- Idempotent. Requires the pgvector extension (image: pgvector/pgvector:pg16, or
-- `CREATE EXTENSION vector` permission on a managed Postgres: Railway, Supabase and Neon
-- all ship it).
--
-- Embedding dimension is fixed at 256 to match packages/caching HashingEmbedder. Using a
-- different embedder (e.g. a 384-dim sentence-transformer) needs a new column size.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS llm_cache (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id    VARCHAR(128) NOT NULL,
    model         VARCHAR(256) NOT NULL,
    scope_hash    CHAR(64)     NOT NULL,     -- sha256(system prompt + namespace)
    prompt_hash   CHAR(64)     NOT NULL,     -- sha256(normalised prompt)
    prompt        TEXT         NOT NULL,
    response      TEXT         NOT NULL,
    embedding     vector(256)  NOT NULL,
    input_tokens  INTEGER      NOT NULL DEFAULT 0,
    output_tokens INTEGER      NOT NULL DEFAULT 0,
    hits          INTEGER      NOT NULL DEFAULT 0,
    saved_usd     NUMERIC(14,8) NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    expires_at    TIMESTAMPTZ  NOT NULL,
    last_hit_at   TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_llm_cache_prompt
    ON llm_cache (project_id, model, scope_hash, prompt_hash);

CREATE INDEX IF NOT EXISTS idx_llm_cache_scope
    ON llm_cache (project_id, model, scope_hash, expires_at);

CREATE INDEX IF NOT EXISTS idx_llm_cache_expiry ON llm_cache (expires_at);

-- Scale-out option (>~100k entries per scope). Approximate search interacts with the scope
-- filter above, so verify recall on your data first:
--   CREATE INDEX idx_llm_cache_embedding ON llm_cache USING hnsw (embedding vector_cosine_ops);

INSERT INTO schema_migrations (version) VALUES ('007_phase7_cache')
ON CONFLICT DO NOTHING;
