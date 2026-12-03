# Runbook: Backups and restore

## What exists

- A daily `pg_dump` (custom format) of the whole database, uploaded to a private S3-compatible bucket with a SHA-256 file, by the `backup` service
  at `BACKUP_HOUR_UTC` (default 03:00 UTC). The script refuses to run without an upload target.
- After each backup the service **restores the dump into a scratch database** and checks that migrations and organizations are present, then
  drops it (`scripts/verify_backup.sh`). A log line `restore verified` means the backup is usable; `verification FAILED` is an alert.

## What this does and does not give you (be honest with customers)

| | Value |
|---|---|
| Recovery point objective (RPO) | up to **24 hours** of data. A daily dump cannot do better. |
| Recovery time objective (RTO) | the time to restore the dump plus redeploy; grows with database size. Measure it in the drill below. |
| Point-in-time recovery | **not configured.** It needs continuous WAL archiving (for example pgBackRest or WAL-G to the bucket) or a managed Postgres that provides it. |
| Telemetry in Redis | not backed up (transient queue). |

If 24 hours of loss is not acceptable for paying customers, add WAL archiving or move to a managed Postgres with point-in-time recovery before launch.
Weigh that against the fact that the data is observability telemetry that customers can regenerate, while the account, key and billing tables are the irreplaceable part.

## Bucket settings

Private; server-side encryption on; a **lifecycle rule** deleting objects older than 30 days (this also bounds how long deleted customer data survives in backups);
a separate access key that can write but not delete, if your provider supports it; versioning on.

## Restore procedure

1. **Decide the target.** Prefer restoring into a *new* database and switching over, rather than overwriting the live one.
2. Download and check:
   ```bash
   aws --endpoint-url "$BACKUP_S3_ENDPOINT" s3 cp "$BACKUP_S3_URI/forge_obs_<stamp>.dump" .
   aws --endpoint-url "$BACKUP_S3_ENDPOINT" s3 cp "$BACKUP_S3_URI/forge_obs_<stamp>.dump.sha256" .
   sha256sum -c forge_obs_<stamp>.dump.sha256
   ```
3. Create the empty database with the extension, then restore:
   ```bash
   psql "$ADMIN_URL" -c 'CREATE DATABASE forge_obs_restored'
   psql "$ADMIN_URL/forge_obs_restored" -c 'CREATE EXTENSION IF NOT EXISTS vector'
   pg_restore --no-owner --no-privileges --exit-on-error --dbname "$ADMIN_URL/forge_obs_restored" forge_obs_<stamp>.dump
   ```
4. **Re-create roles and grants.** A dump does not contain roles, and the backup uses `--no-privileges`, so a restored database has the tables,
   policies and functions but no `forge_app` role and no grants. Migrations 008 and 009 contain them and are idempotent, so apply those two files directly:
   ```bash
   psql "$ADMIN_URL/forge_obs_restored" -v ON_ERROR_STOP=1 -f data/seed/008_phase8_tenancy.sql -f data/seed/009_phase9_ops.sql
   psql "$ADMIN_URL/forge_obs_restored" -c "ALTER ROLE forge_app WITH LOGIN PASSWORD '<password>'"
   ```
   The API refuses to start unless row-level security is effective for its role, so a missed grant or role shows up immediately at startup.
5. Point `DATABASE_URL` on the services at the restored database (or rename databases), redeploy, run `make smoke`.
6. Spans written after the backup are gone; anything still in Redis will flow in. Tell affected customers.

## Quarterly drill (put it in the calendar)

1. Restore the latest dump into a scratch database using the steps above, on a clean machine, *without* using the verify script.
2. Run `python scripts/migrate.py --check` against it and click through the dashboard against a staging API.
3. Record the elapsed time (your measured RTO) and anything that surprised you; fix the runbook where it was wrong.

## Before risky operations

Take an on-demand dump first: `BACKUP_ALLOW_LOCAL=true DATABASE_ADMIN_URL=... scripts/backup_postgres.sh`, or run the same with the bucket variables set.
