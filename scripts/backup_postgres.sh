#!/usr/bin/env bash
# scripts/backup_postgres.sh: dump the database and ship it off-box.
#
#   DATABASE_ADMIN_URL=postgresql://forge:...@postgres.railway.internal:5432/forge_obs \
#   BACKUP_S3_URI=s3://my-bucket/forgeobserver  BACKUP_S3_ENDPOINT=https://<account>.r2.cloudflarestorage.com \
#   AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...  scripts/backup_postgres.sh
#
# Custom-format dump (pg_dump -Fc: compressed, restorable selectively), SHA-256 alongside, uploaded to
# BACKUP_S3_URI. Refuses to run without an upload target (a backup that only lives on the database host
# or an ephemeral container is not a backup) unless BACKUP_ALLOW_LOCAL=true. Never prints credentials.
# The dump contains customer prompts and responses: use a private bucket with encryption at rest.
set -euo pipefail

: "${DATABASE_ADMIN_URL:?set DATABASE_ADMIN_URL (owner connection string)}"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
KEEP_LOCAL="${BACKUP_KEEP_LOCAL:-2}"
if [[ -z "${BACKUP_S3_URI:-}" && "${BACKUP_ALLOW_LOCAL:-false}" != "true" ]]; then
  echo "error: BACKUP_S3_URI is not set; refusing to keep the only copy next to the database" >&2
  echo "       (set BACKUP_ALLOW_LOCAL=true for a local-only dump, e.g. before a risky migration)" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
file="$BACKUP_DIR/forge_obs_${stamp}.dump"

echo "dumping to $file"
pg_dump --format=custom --no-owner --no-privileges --dbname="$DATABASE_ADMIN_URL" --file="$file"
size="$(wc -c < "$file")"
[[ "$size" -gt 1024 ]] || { echo "error: dump is only ${size} bytes; treating as failed" >&2; rm -f "$file"; exit 1; }
# Fail now, not at restore time, if the archive is unreadable.
pg_restore --list "$file" > /dev/null
( cd "$BACKUP_DIR" && sha256sum "$(basename "$file")" > "$(basename "$file").sha256" )

if [[ -n "${BACKUP_S3_URI:-}" ]]; then
  endpoint=()
  [[ -n "${BACKUP_S3_ENDPOINT:-}" ]] && endpoint=(--endpoint-url "$BACKUP_S3_ENDPOINT")
  aws "${endpoint[@]}" s3 cp "$file" "${BACKUP_S3_URI%/}/$(basename "$file")" --only-show-errors
  aws "${endpoint[@]}" s3 cp "$file.sha256" "${BACKUP_S3_URI%/}/$(basename "$file").sha256" --only-show-errors
  echo "uploaded $(basename "$file") (${size} bytes)"
fi

# Keep only the newest few local copies.
ls -1t "$BACKUP_DIR"/forge_obs_*.dump 2>/dev/null | tail -n +"$((KEEP_LOCAL + 1))" | while read -r old; do
  rm -f "$old" "$old.sha256"
done
echo "backup ok: $(basename "$file")"
