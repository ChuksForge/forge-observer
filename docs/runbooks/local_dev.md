# Local Development Runbook

## First-time setup

```bash
# 1. Clone and configure environment
git clone https://github.com/ChuksForge/forge-observer
cd forge-observer
cp .env.example .env
# Edit .env — ANTHROPIC_API_KEY is the only required field for local dev

# 2. Start all services
make up
# Wait ~15 seconds for Postgres to initialise on first run

# 3. Apply database schema (run once, idempotent)
make db-init

# 4. Seed sample data so charts have something to show
make seed

# 5. Backfill hourly metrics for the analytics tab
make backfill

# 6. Verify services are healthy
curl http://localhost:8000/health
curl http://localhost:8001/health
# Both should return {"status": "ok", ...}

# 7. Run the SDK end-to-end test
export ANTHROPIC_API_KEY=sk-ant-...
make sdk-example

# 8. Start the Next.js dashboard (optional)
make web-dev
# → http://localhost:3000
```

## Daily workflow

```bash
make up          # start everything
make logs        # tail all logs
make db-shell    # psql for ad-hoc queries
make redis-shell # redis-cli for queue inspection
make down        # stop everything
```

## Useful psql queries

```sql
-- Count spans by project
SELECT project_id, count(*), avg(latency_ms)::int AS avg_ms
FROM spans GROUP BY project_id;

-- Top 10 slowest spans
SELECT span_id, model, latency_ms, cost_usd
FROM spans ORDER BY latency_ms DESC LIMIT 10;

-- Hallucination rate by model
SELECT model,
       count(*) AS total,
       count(*) FILTER (WHERE hallucination_score >= 0.5) AS flagged,
       round(avg(hallucination_score)::numeric, 3) AS avg_score
FROM spans
WHERE hallucination_score IS NOT NULL
GROUP BY model ORDER BY avg_score DESC;

-- Cost last 24h by project
SELECT project_id, sum(cost_usd)::numeric(10,6) AS total_cost
FROM spans
WHERE started_at >= NOW() - INTERVAL '24 hours'
GROUP BY project_id ORDER BY total_cost DESC;

-- Queue depth
SELECT llen('forge:ingest:spans');   -- run in redis-cli, not psql
```

## Resetting the database

```bash
make down-v      # stop services AND wipe all volumes
make up          # restart fresh
make db-init     # reapply schema
make seed        # reseed sample data
```

## Troubleshooting

**Ingest returning 503 / queue health error**
Redis may not be ready yet. Check: `docker compose ps` — redis should show `healthy`.
Fix: `docker compose restart ingest`

**Worker not consuming spans**
Check worker logs: `make logs-worker`
Common cause: DATABASE_URL wrong in .env, or schema not applied.
Fix: `make db-init` then `docker compose restart worker`

**`make sdk-example` failing with 401**
The ingest service requires `Authorization: Bearer <key>`. The SDK sends `FORGE_API_KEY`.
Check `.env` has `FORGE_API_KEY` set (any non-empty string works in local development).

**Postgres connection refused**
Container may still be starting. Wait 10s, retry.
Check: `docker compose logs postgres | tail -20`
