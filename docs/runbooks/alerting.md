# Alerting Runbook

## Set up
```bash
make db-migrate-005                 # alerting columns, one-open-incident index, scoring repair
cp .env.example .env                # beat/celery services read it (SLACK_/SENDGRID_/RESEND_ keys)
docker compose up -d celery beat    # beat = exactly ONE replica
```
Alert evaluation runs every 60 s. `ENABLE_ALERTING=false` pauses it.

## Create a rule
```bash
curl -X POST localhost:8000/api/v1/alerts/rules -H 'content-type: application/json' -d '{
  "project_id": "prod-chatbot", "name": "Hallucination spike",
  "metric": "hallucination_rate", "operator": "gt", "threshold": 0.2,
  "window_secs": 300, "min_samples": 20, "severity": "critical",
  "channel": "slack", "channel_config": {"url": "https://hooks.slack.com/services/..."}}'

curl -X POST localhost:8000/api/v1/alerts/rules/<id>/test          # send a test message
curl -X POST 'localhost:8000/api/v1/alerts/evaluate?project_id=prod-chatbot'   # dry run
```
Ratios are fractions: `0.2` means 20%. Latency is milliseconds, cost is USD.

"Accuracy dropped by 20%":
`{"metric": "eval_accuracy", "mode": "relative_change", "operator": "lt", "threshold": -20}`

## Rule fields
| Field | Default | Meaning |
|---|---|---|
| metric | required | see `GET /alerts/metrics` |
| operator, threshold | required | `gt gte lt lte eq`; in relative mode the threshold is a percent change |
| window_secs | 300 | evaluation window, 60-86400 |
| mode | absolute | `relative_change` compares the window with the previous window of the same length |
| min_samples | 5 | refuse to judge a window with fewer samples (not applied to request_count or eval metrics) |
| cooldown_secs | 300 | after an incident resolves, ignore new breaches for this long (anti-flapping) |
| severity | warning | info / warning / critical |
| notify_on_resolve | true | send a "resolved" message |
| channel, channel_config | slack | see below |

## Behaviour
- **One open incident per rule** (enforced by a unique index). A continuing breach sends nothing new.
- **Auto-resolve** on the first OK evaluation, with a resolved message.
- **Missing or insufficient data never fires and never resolves.** If traffic stops, an open incident stays open until data returns or you resolve it.
- **Hallucination metrics count scored spans only.** Spans appear after the scoring task runs (about 30 s).
- **Eval metrics** use the most recent completed eval run in the project; the window is ignored. Relative mode compares with the previous completed run of that run's suite.
- Pausing a rule closes its open incident. Manual resolve (`POST /alerts/incidents/{id}/resolve`) sends no message and starts the cooldown. **Deleting a rule deletes its incident history.**

## Channels
| Channel | channel_config | Environment |
|---|---|---|
| slack | `{"url": "https://hooks.slack.com/..."}` (or omit and set `SLACK_WEBHOOK_URL`) | |
| email | `{"to": ["a@x.com"]}` (max 10) | `ALERT_EMAIL_FROM` plus `SENDGRID_API_KEY` or `RESEND_API_KEY` |
| webhook | `{"url": "https://...", "secret": "optional"}` | |

Webhook requests carry `X-Forge-Event`, `X-Forge-Timestamp` and, with a secret,
`X-Forge-Signature: sha256=HMAC_SHA256(secret, "<timestamp>.<raw body>")`. Verify against the raw bytes and reject old timestamps:
```python
expected = "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
ok = hmac.compare_digest(expected, request.headers["X-Forge-Signature"])
```

## Delivery
The incident is saved before any message is sent. Failed deliveries are retried on later runs (default 5 attempts, `FORGE_ALERTS_MAX_NOTIFY_ATTEMPTS`); permanent failures (bad URL, 4xx) stop at once. See `notification_sent`, `notification_attempts`, `notification_error` on `GET /alerts/incidents`. A "resolved" message is only sent if the "fired" message was delivered.

## Security
- Webhook URLs to private, loopback, link-local or metadata addresses are rejected at creation and again at send time (names are resolved and every address checked); redirects are never followed. `FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS=true` disables this (development only).
- Secrets (webhook URL, signing secret) are never returned by the API; rules show a masked `channel_target`.
- Residual risk: a hostile DNS server could answer differently between the check and the connection (DNS rebinding). Restrict worker egress at the network level if webhooks are open to untrusted users.
- Per-project authorisation is provided by the tenancy layer (see tenancy.md).

## Troubleshooting
| Symptom | Check |
|---|---|
| Nothing ever fires | `POST /alerts/evaluate?project_id=...` (dry run) shows each rule's status; `insufficient_data` usually means too few samples in the window |
| `skipped_locked` in task results | another evaluation run was still going; harmless |
| Incident open, `notification_sent=false` | read `notification_error`; for Slack/email check the env vars exist in the **celery** container |
| Webhook "rejected" | the URL resolves to a private address |
| Periodic tasks not running | `docker compose ps` shows `beat` and `celery` up; beat must have exactly one replica |

## Known limitations
No PagerDuty channel. No per-model or per-tag rule filters (project-wide only). Eval metrics ignore the window and span suites. Rules are evaluated one query each (fine for hundreds of rules, not thousands).
