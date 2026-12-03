# Architecture

## System overview

```mermaid
flowchart LR
  subgraph client["Your application"]
    SDK["forge-sdk (Python)<br/>patches Anthropic and OpenAI clients"]
  end

  subgraph hot["Hot path (off the request path)"]
    ING["Ingest API :8001<br/>API key auth, validation,<br/>monthly cap (429)"]
    Q[("Redis<br/>span queue")]
  end

  subgraph async["Async processing"]
    WRK["Queue consumer<br/>batched inserts"]
    BEAT["Celery beat + workers<br/>rollups, hallucination scoring,<br/>alert evaluation, retention"]
  end

  DB[("PostgreSQL 16<br/>spans, hourly rollups,<br/>row-level security per org")]
  API["Dashboard API :8000<br/>FastAPI: analytics, traces, evals,<br/>alerts, prompts, cache, guardrails,<br/>org, keys, billing"]
  WEB["Dashboard :3000<br/>Next.js 14"]

  JUDGE["Claude (judge model)"]
  NOTIFY["Slack, email, webhooks"]
  STRIPE["Stripe"]

  SDK -- "POST /ingest/spans<br/>batched, async" --> ING
  ING --> Q --> WRK --> DB
  BEAT <--> DB
  BEAT -- "score responses" --> JUDGE
  BEAT -- "incidents" --> NOTIFY
  DB --> API --> WEB
  API <--> STRIPE
```

Rendered copies: [`diagrams/system.svg`](diagrams/system.svg), source in [`diagrams/system.mmd`](diagrams/system.mmd).

## Life of a trace

```mermaid
sequenceDiagram
  autonumber
  participant App as Your app + forge-sdk
  participant Ing as Ingest API
  participant Redis
  participant Wrk as Queue consumer
  participant PG as PostgreSQL
  participant Beat as Celery beat
  participant LLM as Claude (judge)
  participant Out as Slack / email / webhook

  App->>Ing: POST /ingest/spans (batched in the background)
  Ing->>Ing: authenticate key, validate, check monthly cap
  Ing->>Redis: enqueue spans
  Ing-->>App: 200 OK
  Wrk->>Redis: pop batch
  Wrk->>PG: insert spans
  loop every 30s
    Beat->>PG: unscored spans, newest first (batch of 10)
    Beat->>LLM: judge each response
    Beat->>PG: store score, severity, flagged claims
  end
  loop every 60s
    Beat->>PG: roll spans up into hourly metrics
    Beat->>PG: evaluate alert rules
    Beat-->>Out: notify when a rule fires or resolves
  end
```

Rendered copy: [`diagrams/trace-lifecycle.svg`](diagrams/trace-lifecycle.svg).

## Services

| Service | Port | Purpose |
|---------|------|---------|
| `api` | 8000 | Dashboard read API: traces, analytics, evals, alerts, prompts, cache, guardrails, org and billing |
| `ingest` | 8001 | SDK span ingestion. Authenticates, validates, meters, enqueues. |
| `consumer` | n/a | Pops span batches from Redis and writes them to Postgres |
| `celery` + `beat` | n/a | Scheduled work: rollups, scoring, alert evaluation, usage flush, retention |
| `postgres` | 5432 | Primary datastore (PostgreSQL 16 with pgvector) |
| `redis` | 6379 | Span queue and usage counters |
| `web` | 3000 | Next.js dashboard. Run from `apps/web`; not part of `docker-compose.yml`. |

## Scheduled jobs (Celery beat)

| Job | Interval | What it does |
|-----|----------|--------------|
| `aggregate_metrics` | 60 s | Rolls spans into the hourly metrics table |
| `denormalize_traces` | 30 s | Upserts one row per trace into the `traces` table from spans (10-minute lookback) |
| `score_hallucination` | 30 s | Judges a batch of unscored responses |
| `evaluate_alerts` | 60 s | Evaluates active alert rules and sends notifications |
| `flush_usage` | 60 s | Persists per-organization usage counters from Redis to Postgres |
| `retention` | 6 h | Deletes telemetry past its retention (does nothing unless `FORGE_RETENTION_ENABLED=true`) |

See [design decisions](design-decisions.md) for why the pieces are arranged this way.
