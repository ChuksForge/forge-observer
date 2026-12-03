# ══════════════════════════════════════════════════════════════
# ForgeObserver — Developer Makefile
# ══════════════════════════════════════════════════════════════
# Usage: make <target>
# Run `make help` to see all commands.

.PHONY: help up down build logs ps \
        db-init db-reset db-migrate-006 db-migrate-007 db-migrate-008 migrate migrate-status smoke db-app-role up-enforced db-shell redis-shell \
        install install-sdk test test-sdk test-api test-postgres lint fmt \
        worker-shell api-shell ingest-shell \
        sdk-example venv seed-samples

SHELL := /bin/bash
.DEFAULT_GOAL := help

# Python for host-side targets (seed, migrate, tests, ...): the project's virtualenv once `make venv` has been run,
# otherwise the system python3. Many Linux systems ship no plain `python` command.
PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)

# Run a script from ./scripts inside a compose container. The image already has asyncpg and the other dependencies and
# reaches Postgres on the compose network, so nothing has to be installed on the host (and no internet is needed).
RUN_SCRIPT = docker compose run --rm --no-deps -T -v "$(CURDIR)/scripts:/app/scripts:ro"

# ── Docker ────────────────────────────────────────────────────

up: ## Start all services (detached), rebuilding images if a Dockerfile changed
	docker compose up -d --build
	@echo ""
	@echo "  Services running:"
	@echo "  → Main API:    http://localhost:8000"
	@echo "  → Ingest API:  http://localhost:8001"
	@echo "  → API Docs:    http://localhost:8000/docs"
	@echo ""

up-debug: ## Start all services + Redis Commander UI
	docker compose --profile debug up -d

down: ## Stop all services
	docker compose down

down-v: ## Stop all services and wipe volumes (full reset)
	docker compose down -v
	@echo "All volumes wiped."

build: ## Rebuild all Docker images
	docker compose build --no-cache

logs: ## Tail logs from all services
	docker compose logs -f

logs-ingest: ## Tail ingest service logs
	docker compose logs -f ingest

logs-worker: ## Tail worker logs
	docker compose logs -f worker

logs-api: ## Tail main API logs
	docker compose logs -f api

ps: ## Show running service status
	docker compose ps

# ── Database ──────────────────────────────────────────────────

db-init: ## Apply schema to database (run once after first `make up`)
	@echo "Applying schema..."
	for f in schema 002_phase2_indexes 003_phase3_scoring 004_phase4_eval 005_phase5_alerts 006_phase6_prompts 007_phase7_cache 008_phase8_tenancy 009_phase9_ops; do \
		docker compose exec -T postgres psql -U forge forge_obs -v ON_ERROR_STOP=1 -f /schema/$$f.sql || exit 1; \
	done
	@echo "Schema and migrations applied."

db-reset: ## Wipe and recreate database schema (destructive!)
	@echo "WARNING: This will delete all data. Press Ctrl+C to cancel..."
	@sleep 3
	docker compose exec postgres psql -U forge -c "DROP DATABASE IF EXISTS forge_obs;"
	docker compose exec postgres psql -U forge -c "CREATE DATABASE forge_obs;"
	$(MAKE) db-init

db-shell: ## Open a psql shell
	docker compose exec postgres psql -U forge forge_obs

redis-shell: ## Open a redis-cli shell
	docker compose exec redis redis-cli

# ── Python / SDK ──────────────────────────────────────────────

venv: ## Create .venv with the host-side dependencies (needed for the SDK example and the tests; needs internet)
	rm -rf .venv
	python3 -m venv .venv
	.venv/bin/python -m pip install "asyncpg>=0.29" python-dotenv \
		&& .venv/bin/python -m pip install -e ".[all,dev]" \
		|| { rm -rf .venv; echo ""; echo "  venv setup failed (is the internet reachable?). The partial .venv was removed."; exit 1; }
	@echo ""
	@echo "  .venv is ready. Make targets use it automatically."

install: ## Install all Python dependencies into the active environment (prefer `make venv`)
	$(PYTHON) -m pip install "asyncpg>=0.29" python-dotenv
	$(PYTHON) -m pip install -e ".[all,dev]"

install-sdk: ## Install just the SDK (for testing in other projects)
	$(PYTHON) -m pip install -e packages/sdk/python

test: ## Run all tests
	$(PYTHON) -m pytest tests/ -v --tb=short

test-sdk: ## Run SDK unit tests only
	$(PYTHON) -m pytest tests/api/ tests/integration/ -v --tb=short -k "sdk"

test-postgres: ## Run Postgres-backed tests in a throwaway pgvector container
	./scripts/run_pg_tests.sh

test-unit: ## Run unit tests (no external deps)
	$(PYTHON) -m pytest tests/ -v --tb=short -m "not integration"

lint: ## Run ruff linter
	$(PYTHON) -m ruff check packages/ apps/ tests/

fmt: ## Auto-format with ruff
	$(PYTHON) -m ruff format packages/ apps/ tests/

typecheck: ## Run mypy type checker
	$(PYTHON) -m mypy packages/sdk/python/forge_sdk/ --ignore-missing-imports

# ── Service shells ────────────────────────────────────────────

api-shell: ## Shell into the API container
	docker compose exec api /bin/bash

ingest-shell: ## Shell into the ingest container
	docker compose exec ingest /bin/bash

worker-shell: ## Shell into the worker container
	docker compose exec worker /bin/bash

# ── SDK Demo ──────────────────────────────────────────────────

sdk-example: ## Run the SDK example script (requires ANTHROPIC_API_KEY)
	@echo "Running SDK example..."
	FORGE_DEBUG=true FORGE_API_KEY=local FORGE_PROJECT=example \
		$(PYTHON) scripts/sdk_example.py

# ── CI ────────────────────────────────────────────────────────

ci: lint typecheck test ## Run full CI pipeline locally

# ── Help ─────────────────────────────────────────────────────

help: ## Show this help message
	@echo ""
	@echo "ForgeObserver — Developer Commands"
	@echo "══════════════════════════════════"
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'
	@echo ""

seed: ## Seed 300 sample spans across 3 projects and build the hourly rollups (runs in the worker container)
	$(RUN_SCRIPT) worker python scripts/seed_db.py
	$(RUN_SCRIPT) worker python scripts/backfill_metrics.py --hours 24

seed-samples: ## Add sample prompts, evals, alert rules, cache and guardrail data (runs in containers; see docs/sample-data.md)
	$(RUN_SCRIPT) worker python scripts/seed_samples.py
	$(RUN_SCRIPT) worker python scripts/backfill_metrics.py --hours 168

backfill: ## Backfill metrics_hourly from raw spans (last 24h)
	$(RUN_SCRIPT) worker python scripts/backfill_metrics.py --hours 24

backfill-full: ## Backfill metrics_hourly from raw spans (last 7 days)
	$(RUN_SCRIPT) worker python scripts/backfill_metrics.py --hours 168

evals-list: ## List available eval suites for default project
	$(PYTHON) scripts/run_evals.py --project prod-chatbot --list-suites

web-dev: ## Start Next.js dashboard in dev mode
	cd apps/web && npm install && npm run dev

web-build: ## Build Next.js dashboard for production
	cd apps/web && npm install && npm run build

db-migrate-002: ## Apply the index migration
	docker compose exec postgres psql -U forge forge_obs -f /schema/002_phase2_indexes.sql

worker-beat: ## Start Celery beat scheduler (local, no Docker)
	$(PYTHON) -m celery -A apps.worker.worker beat --loglevel=info

worker-celery: ## Start Celery worker (local, no Docker)
	$(PYTHON) -m celery -A apps.worker.worker worker --loglevel=info --concurrency=2

db-migrate-003: ## Apply the scoring_jobs migration
	docker compose exec postgres psql -U forge forge_obs -f /schema/003_phase3_scoring.sql

score-backfill: ## Score one batch (50) of unscored spans (runs in the celery container; needs ANTHROPIC_API_KEY)
	$(RUN_SCRIPT) celery python scripts/score_backfill.py

db-migrate-004: ## Apply the eval_cases migration
	docker compose exec postgres psql -U forge forge_obs -f /schema/004_phase4_eval.sql

db-migrate-005: ## Apply the alerting migration (also repairs mis-scored spans)
	docker compose exec postgres psql -U forge forge_obs -f /schema/005_phase5_alerts.sql

migrate: ## Apply pending migrations with the deploy runner (DATABASE_ADMIN_URL or DATABASE_URL, owner role)
	$(PYTHON) scripts/migrate.py

migrate-status: ## Show pending migrations without changing anything
	$(PYTHON) scripts/migrate.py --status

smoke: ## Post-deploy smoke test: make smoke API=https://... INGEST=https://... [KEY=fobs_... PROJECT=...]
	$(PYTHON) scripts/smoke_test.py --api $(API) --ingest $(INGEST) $(if $(KEY),--api-key $(KEY) --project $(PROJECT),)

db-migrate-008: ## Apply the tenancy migration (apply 001-007 first)
	docker compose exec postgres psql -U forge forge_obs -v ON_ERROR_STOP=1 -f /schema/008_phase8_tenancy.sql

db-app-role: ## Give the restricted forge_app role a login (password: FORGE_APP_DB_PASSWORD, dev default 'forge_app')
	echo "ALTER ROLE forge_app WITH LOGIN PASSWORD :'pw'" | docker compose exec -T postgres \
	  psql -U forge forge_obs -v ON_ERROR_STOP=1 -v pw="$${FORGE_APP_DB_PASSWORD:-forge_app}"

up-enforced: ## Start the stack with authentication enforced and the API on the restricted DB role
	docker compose -f docker-compose.yml -f docker-compose.enforced.yml up -d

db-migrate-007: ## Apply the semantic cache migration (needs pgvector image)
	docker compose exec postgres psql -U forge forge_obs -v ON_ERROR_STOP=1 -f /schema/007_phase7_cache.sql

db-migrate-006: ## Apply the prompt versioning migration
	docker compose exec postgres psql -U forge forge_obs -v ON_ERROR_STOP=1 -f /schema/006_phase6_prompts.sql
