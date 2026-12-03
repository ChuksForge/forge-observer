#!/usr/bin/env bash
# Run the Postgres-backed tests against a throwaway database.
#
#   scripts/run_pg_tests.sh                 # all Postgres tests
#   scripts/run_pg_tests.sh tests/versioning -k concurrent
#
# Needs Docker and `pip install -e ".[dev]" asyncpg`. Uses the pgvector image so the cache
# migration (cache table) applies. Set FORGE_TEST_DATABASE_URL to use your own database
# instead (migrations are applied to it, so point it at a scratch database).
set -euo pipefail
cd "$(dirname "$0")/.."

MIGRATIONS="schema 002_phase2_indexes 003_phase3_scoring 004_phase4_eval 005_phase5_alerts 006_phase6_prompts 007_phase7_cache 008_phase8_tenancy 009_phase9_ops"
ARGS=("$@")
[ ${#ARGS[@]} -eq 0 ] && ARGS=(tests/integration tests/versioning tests/controls)

if [ -z "${FORGE_TEST_DATABASE_URL:-}" ]; then
  NAME="forge-pg-test-$$"
  PORT="${FORGE_TEST_PG_PORT:-55432}"
  docker run -d --rm --name "$NAME" -e POSTGRES_USER=forge -e POSTGRES_PASSWORD=forge \
    -e POSTGRES_DB=forge_obs_test -p "$PORT:5432" pgvector/pgvector:pg16 >/dev/null
  trap 'docker stop "$NAME" >/dev/null 2>&1 || true' EXIT
  echo "waiting for postgres..."
  for _ in $(seq 1 60); do
    docker exec "$NAME" pg_isready -U forge -d forge_obs_test >/dev/null 2>&1 && break
    sleep 1
  done
  export FORGE_TEST_DATABASE_URL="postgresql://forge:forge@localhost:$PORT/forge_obs_test"
  PSQL=(docker exec -i "$NAME" psql -U forge -d forge_obs_test -v ON_ERROR_STOP=1 -q)
else
  PSQL=(psql "$FORGE_TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -q)
fi

for f in $MIGRATIONS; do
  echo "applying $f"
  "${PSQL[@]}" < "data/seed/$f.sql"
done

pytest "${ARGS[@]}" -v --tb=short -rs
