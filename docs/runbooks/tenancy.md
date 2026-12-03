# Runbook: Multi-tenancy, auth and billing

## Modes

| `FORGE_AUTH_MODE` | Behaviour |
|---|---|
| `dev` (default) | No authentication. Everything belongs to the default organization. Ingest accepts any token and meters nothing. Local development only. |
| `enforced` | Ingest requires an API key. The API requires an API key or a Clerk session token. Usage is metered. The API refuses to start on a role that would bypass row-level security. |

`FORGE_AUTH_REQUIRED=true` (older setting) means `enforced`.

## Setting up enforced mode

1. Apply migrations 001 to 007, then 008, as the **table owner** (`make db-init`).
2. `make db-app-role` gives the restricted `forge_app` role a login (password from
   `FORGE_APP_DB_PASSWORD`; use a long random value outside dev).
3. Point the **API** `DATABASE_URL` at `forge_app`. Ingest and workers keep the owner role.
4. Set `REDIS_URL` for the API (so revoking a key reaches every API process at once).
5. Clerk: create an application with **Organizations required**; set `CLERK_ISSUER`,
   `CLERK_JWKS_URL`, `CLERK_AUTHORIZED_PARTIES`, `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY`,
   `CLERK_SECRET_KEY`. Without Clerk, only API keys can use the API.
6. `make up-enforced` (compose overlay) or the equivalent environment on your platform.

Migration 008 turns existing single-tenant data into the default organization: each distinct
`project_id` found in data becomes a project (one-time scan; slow on a very large `spans` table),
and the default organization is kept on the unmetered `enterprise` plan.

## How isolation works

- `projects.key` is globally unique and is what every data table stores in `project_id`.
- An API key identifies one project. Ingest rejects spans naming any other project (403).
- Every API connection is scoped by `ScopedPool`, which sets `app.org_id` on acquire and clears
  it on release (a connection that cannot be cleared is terminated, never reused).
- Row-level security policies on every table go through `projects`, which is filtered by
  `app.org_id`. With no scope set, nothing is visible.
- Routes check `?project_id=` in the auth dependency and `ensure_project()` for body fields.
- **Routes that look up rows by id** (a prompt version, eval suite, alert rule) rely on RLS alone.
  That is why the API refuses to start in enforced mode if its role is a superuser, has
  BYPASSRLS, or owns the tables (override: `FORGE_ALLOW_PRIVILEGED_DB=true`, not recommended).
- The only cross-tenant operations available to `forge_app` are the `SECURITY DEFINER` functions
  in migration 008 (key lookup, Clerk org provisioning, Stripe plan changes).

Do not run the API behind a **transaction-mode pooler** (pgbouncer transaction mode, Supabase's
port-6543 pooler): the tenant scope is a session setting. Use a direct or session-mode connection.

## API keys

Format `fobs_` + 43 URL-safe characters (256 bits), stored as SHA-256 plus a display prefix. The
secret is shown once at creation. Scopes: `ingest` (send spans) and `api` (read and manage via the
API; the SDK needs it for prompt registration and the cache). Keys can expire. Revocation clears
the Redis cache entry at once; if Redis is unreachable the cache TTL (5 minutes) bounds the delay.
Keys can never create keys, revoke keys or touch billing. Those need an organization admin.

## Metering and plans

- A trace is a span with no parent (root span). Counters are `INCRBY`s in Redis, flushed to
  `usage_monthly` every minute by the worker (`GREATEST`, so repeats are safe) and re-seeded
  from Postgres if Redis is lost.
- Plan limits live in `packages/tenancy/plans.py` and can be overridden with a JSON file
  (`FORGE_PLANS_FILE`). Free: 10,000 traces/month. The free-plan eval-run (100), project (3) and
  member numbers are placeholders chosen here. Unknown plan names fall back to **free**.
- A free organization over its cap gets 429 with `Retry-After` until the next UTC month. The SDK
  drops 4xx responses without retrying. A batch that starts under the cap is accepted whole, so
  the cap can be exceeded by less than one batch. A refused batch is not counted.
- If metering (Redis) is down, ingest accepts the batch rather than losing telemetry.
- Eval runs are counted from Postgres. Project count is checked on creation.

## Billing (Stripe)

Optional; metering works without it. Set `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`,
`STRIPE_PRICE_PRO`, `FORGE_APP_URL`. In Stripe, point a webhook at
`POST /api/v1/billing/webhook` and subscribe to `checkout.session.completed`,
`customer.subscription.updated` and `customer.subscription.deleted`. The signature is verified
against the raw body (5-minute tolerance), each event id is processed once, and the event record
and plan change are one transaction. `active`, `trialing` and `past_due` keep the paid plan;
`canceled`, `unpaid` and `incomplete_expired` return to free. Organizations with
`plan_status = 'manual'` (the default org, or enterprise deals you set by hand) ignore billing events.

## Limitations to know about

- **Members limit is not enforced** (Clerk manages membership; only `max_projects`, eval runs and
  traces are enforced).
- Paid plans are metered but **overage is not billed** and there is no usage-based Stripe reporting.
- No per-key rate limiting and no audit log of key or billing actions.
- Inline eval fallback is disabled in enforced mode (it would run without a tenant scope); the task
  queue must be available.
- Alert evaluation requires `project_id` in enforced mode.
- Existing SDK deployments must create a key and set `project=` to the project key.

## Troubleshooting

- **API refuses to start ("row-level security would not isolate tenants")**: `DATABASE_URL` is not
  the `forge_app` role, or migration 008 was not applied.
- **403 "this API key is for project X"**: set `project=` in `forge.init()` to the project key.
- **429 from ingest**: the organization is at its monthly trace limit (see Settings > usage).
- **Everything is empty after enabling enforced mode**: data whose `project_id` has no project row
  is invisible under RLS. Migration 008 backfills these; later strays need a `projects` row.
- **Upgrade did not take effect**: check the webhook delivery in Stripe; plan changes also clear
  cached keys, so they apply immediately once processed.
