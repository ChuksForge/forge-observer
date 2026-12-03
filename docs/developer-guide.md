# Developer guide

Day-to-day commands and a map of the repository. For first-time setup, start with the [README quickstart](../README.md#quickstart).

## Commands

```bash
make up            # Start all services
make down          # Stop all services
make down-v        # Stop all services and wipe volumes (full reset)
make db-init       # Apply schema (run once after first `make up`)
make db-reset      # Wipe + recreate database (destructive)
make seed          # Seed 300 sample spans across 3 projects (runs in the worker container)
make seed-samples  # Prompts, evals, alert rules, cache and guardrail data (see docs/sample-data.md)
make venv          # Create .venv for the SDK example and the tests
make sdk-example   # Run end-to-end SDK test
make test          # Run full test suite
make test-unit     # Unit tests only (no external dependencies)
make test-postgres # Postgres-backed tests in a throwaway pgvector container
make lint          # Ruff linter
make fmt           # Auto-format
make logs          # Tail all service logs
make db-shell      # psql shell
make redis-shell   # redis-cli shell
make help          # All commands

# Dashboard (from apps/web)
npm run dev        # Dev server on http://localhost:3000
npm run type-check # tsc --noEmit
npm run build      # Next.js production build
npm run build:demo # Static demo into apps/web/demo-dist
```

## Project structure

```
forge-observer/
├── apps/
│   ├── api/          FastAPI dashboard API (:8000)
│   ├── ingest/       SDK span ingestion (:8001)
│   ├── worker/       Async queue consumer
│   └── web/          Next.js dashboard (:3000)
│       └── demo/     Static, backend-free demo build (npm run build:demo)
├── packages/
│   ├── sdk/python/   forge-sdk Python package
│   ├── tracing/      Span model, Tracer, Exporters
│   ├── analytics/    Token counting, pricing models
│   ├── evaluation/   Eval pipeline
│   ├── hallucination/ Detection engine
│   ├── alerts/       Alerting engine
│   ├── versioning/   Prompt registry, diff and statistical compare
│   ├── caching/      Semantic cache
│   ├── routing/      Multi-model routing
│   └── guardrails/   Input/output validation
├── infra/
│   ├── docker/       Dockerfiles
│   └── monitoring/   Prometheus + Grafana
├── data/
│   ├── seed/         schema.sql + seed data
│   └── eval_sets/    Sample evaluation datasets
├── scripts/          Dev + ops scripts
├── tests/            Unit + integration tests
└── docs/             Architecture, design decisions, runbooks, screenshots
```

## Where to read next

| Topic | Document |
|-------|----------|
| How the pieces fit together | [architecture.md](architecture.md) |
| Why the main choices were made | [design-decisions.md](design-decisions.md) |
| How prompt comparison is computed | [statistical-methodology.md](statistical-methodology.md) |
| Operating the stack | [runbooks/](runbooks/) |
