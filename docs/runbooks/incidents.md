# Runbook: Incident playbooks

Format: **Symptom, check, fix, afterwards.** Start with `make smoke` (without a key) to see which layer is unhealthy. Everything below that touches data
assumes you have read backup-restore.md.

## 1. Spans are not appearing (pipeline stalled)

Symptom: `ingest/health/pipeline` returns 503; customers say traces are missing.

1. Read the body: `problems` says either *consumer heartbeat missing or stale* or *queue depth above ...*.
2. **Heartbeat stale**: the consumer is down or stuck. Check the `consumer` logs (`level=error`), then restart it. If it crash-loops, the cause
   is usually a database connection (below) or a bad config (the config guard prints the reason at startup).
3. **Queue deep, heartbeat fine**: the consumer is slower than ingest. Add `consumer` replicas. Check Postgres CPU and locks first; adding consumers to a
   struggling database makes it worse.
4. When the consumer recovers it drains the backlog in order. Nothing in the queue is lost while Redis is healthy.

## 2. Postgres unreachable or restarting

Symptom: API readiness 503 `"db": "unreachable"`; consumer logs `write failed ... batch re-queued`; ingest returns 503 for key lookups it cannot cache.

- The consumer **re-queues** the batch at the front and retries with backoff, so a short outage loses nothing. Ingest keeps accepting spans into
  Redis; keys already cached keep working, uncached keys get 503 (the SDK retries 5xx).
- Fix the database (restart the service; check the volume is attached and not full). Watch the queue drain afterwards.
- If the outage is long, watch Redis memory: back-pressure starts rejecting spans at the maximum queue size.

## 3. Disk full on Postgres

Symptom: errors containing `No space left on device`; the database may stop accepting writes.

1. Increase the database volume size. Do not decrease it.
2. Then enable or shorten retention (`FORGE_RETENTION_ENABLED`) and run it. A large `DELETE` does not return disk to the OS immediately.
3. Add a disk alert at 80%.

## 4. Dead letter list is growing

Symptom: `dead_letter_depth` rising. Items are spans the consumer could not write for a non-outage reason, stored with the error text.

1. Look at the error summary without printing span contents: `python scripts/replay_dead_letter.py --dry-run` (needs `REDIS_URL`).
2. **Fix the cause first** (a too-long field, a bad migration, a schema mismatch), otherwise replays fail again.
3. `python scripts/replay_dead_letter.py --limit 500` moves spans back to the queue (safe to repeat: inserts ignore duplicates). Use
   `--drop-malformed` only for items that are not valid span envelopes.

## 5. A deploy went wrong

1. Check which service: `make smoke`, Sentry, deploy logs.
2. Roll back that service to the previous deployment. The database stays as is; older code works with newer additive migrations.
3. If the *migration* is the problem: the pre-deploy step rolled back its own transaction, so nothing partial exists and the old version kept serving.
   Fix forward with a new migration; never edit an applied one (the runner refuses and tells you).
4. If a migration has already run and is wrong, fix forward. Restore from backup only if data was damaged.

## 6. Redis restarted or lost

Symptom: queue empty after a restart, jobs missing, usage counters at zero.

- Queued spans that were only in memory are lost; the consumer is fine; Celery tasks re-schedule themselves via beat.
- Usage counters are re-seeded from Postgres (`usage_monthly`, flushed every minute), so at most about a minute of counts is lost.
- Check `CONFIG GET maxmemory-policy` is still `noeviction` and persistence is on.

## 7. Consumer killed mid-batch (known residual risk)

The consumer removes a batch from Redis *before* writing it. On SIGTERM it finishes the batch; on a database error it re-queues it. A hard kill
(SIGKILL after the drain window, an out-of-memory kill) between the removal and the commit still loses that batch, at most 50 spans.
Mitigations in place: drain windows, memory headroom, small batches. The complete fix is a reliable queue: move items with `LMOVE` into a per-consumer
processing list, delete them after the commit, and have a startup step that re-queues stale processing lists. Not implemented; do it if you
cannot tolerate that loss.

## 8. Customer cannot send spans

| Symptom | Cause | Fix |
|---|---|---|
| 401 | key invalid, expired or revoked | create a new key in Settings |
| 403 mentioning a project | SDK `project=` differs from the key's project | set `project=` to the project key shown in Settings |
| 403 mentioning the `ingest` scope | key was created without it | create a key with `ingest` |
| 429 | monthly trace limit reached | upgrade, or wait for the reset date in the body; only free-plan limits are enforced |
| 503 | auth backend or database unavailable | incident 2 |

## 9. A customer reports a leaked API key

1. Revoke it (Settings, or `DELETE /api/v1/org/api-keys/{id}` as an admin); takes effect immediately.
2. Check usage for the project for the exposure window (`/org/usage`, and recent spans) for abuse; a leaked ingest key can only *write* spans into that one project.
3. Have the customer create a replacement and rotate.

## 10. Suspected cross-tenant data exposure

Treat as a security incident.

1. Confirm the API's role is restricted: the API refuses to start otherwise (it checks superuser, BYPASSRLS and table ownership). Check `FORGE_ALLOW_PRIVILEGED_DB` is not set.
2. Run `make test-postgres` (the tenant-isolation tests connect as the real `forge_app` role).
3. Identify the affected organizations from logs (`request_id`, `path`, status), rotate affected keys, and notify according to your policy and applicable law.
4. Find the root cause and add a regression test before closing the incident.

## 11. Stripe upgrade did not apply

1. Stripe dashboard, Developers, Webhooks: look for failed deliveries. A 400 means the signature or secret is wrong (`STRIPE_WEBHOOK_SECRET`).
2. The handler applies each event once and the record and plan change are one transaction, so Stripe can safely **resend** the event.
3. An organization with `plan_status = 'manual'` ignores billing events by design.

## 12. Clerk outage

API keys and the SDK are unaffected (they do not use Clerk). The dashboard cannot sign in until Clerk recovers; nothing to do except communicate.

## After every incident

Write down what happened, what you changed, and the check that would have caught it sooner; add that check to your monitoring.
