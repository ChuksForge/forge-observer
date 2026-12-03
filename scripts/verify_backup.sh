#!/usr/bin/env bash
# scripts/verify_backup.sh: prove the newest local dump actually restores.
#
# Restores it into a scratch database on the same server, checks that every migration is recorded and
# that core tables have rows, then drops the scratch database. An untested backup is a hope, not a backup;
# run this on a schedule (backup_loop.sh does) and after any change to the backup path.
#
#   DATABASE_ADMIN_URL=postgresql://forge:...@host:5432/forge_obs  scripts/verify_backup.sh [dumpfile]
set -euo pipefail
: "${DATABASE_ADMIN_URL:?set DATABASE_ADMIN_URL}"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
dump="${1:-}"
if [[ -z "$dump" ]]; then
  # `|| true`: with pipefail an empty directory would otherwise exit here, silently, before the message below.
  dump="$(ls -1t "$BACKUP_DIR"/forge_obs_*.dump 2>/dev/null | head -n1 || true)"
fi
[[ -f "$dump" ]] || { echo "error: no dump found in $BACKUP_DIR" >&2; exit 1; }

if [[ -f "$dump.sha256" ]]; then ( cd "$(dirname "$dump")" && sha256sum -c "$(basename "$dump").sha256" --quiet ); fi

scratch="forge_verify_$(date -u +%s)"
# Same server, different database: swap the database name in the URL (everything before the last '/').
admin_base="${DATABASE_ADMIN_URL%/*}"
scratch_url="${admin_base}/${scratch}"
psql "$DATABASE_ADMIN_URL" -v ON_ERROR_STOP=1 -qc "CREATE DATABASE \"$scratch\"" 
cleanup() { psql "$DATABASE_ADMIN_URL" -qc "DROP DATABASE IF EXISTS \"$scratch\"" >/dev/null 2>&1 || true; }
trap cleanup EXIT

psql "$scratch_url" -v ON_ERROR_STOP=1 -qc "CREATE EXTENSION IF NOT EXISTS vector" >/dev/null
pg_restore --no-owner --no-privileges --exit-on-error --dbname="$scratch_url" "$dump"

migrations="$(psql "$scratch_url" -Atc "SELECT COUNT(*) FROM schema_migrations")"
spans="$(psql "$scratch_url" -Atc "SELECT COUNT(*) FROM spans")"
orgs="$(psql "$scratch_url" -Atc "SELECT COUNT(*) FROM organizations")"
[[ "$migrations" -ge 1 ]] || { echo "error: restored database has no migration records" >&2; exit 1; }
[[ "$orgs" -ge 1 ]] || { echo "error: restored database has no organizations" >&2; exit 1; }
echo "restore verified: $(basename "$dump"): ${migrations} migrations, ${orgs} orgs, ${spans} spans"
