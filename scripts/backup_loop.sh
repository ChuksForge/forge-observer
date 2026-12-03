#!/usr/bin/env bash
# scripts/backup_loop.sh: run backup_postgres.sh once a day at BACKUP_HOUR_UTC (default 03).
# Declarative alternative to a cron service (Railway's IaC file has no cron field). If a backup fails the
# loop logs the error and tries again next hour, so one bad run does not stop the schedule.
set -uo pipefail
HOUR="${BACKUP_HOUR_UTC:-03}"
last_day=""
echo "backup loop started: daily at ${HOUR}:00 UTC"
while true; do
  today="$(date -u +%Y-%m-%d)"; now_hour="$(date -u +%H)"
  if [[ "$now_hour" == "$HOUR" && "$last_day" != "$today" ]]; then
    if bash "$(dirname "$0")/backup_postgres.sh"; then
      last_day="$today"
      if [[ "${BACKUP_VERIFY:-true}" == "true" ]]; then
        bash "$(dirname "$0")/verify_backup.sh" || echo "WARNING: backup verification FAILED" >&2
      fi
    else
      echo "ERROR: backup failed; will retry next cycle" >&2
    fi
  fi
  sleep 300
done
