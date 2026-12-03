# ForgeObserver

**LLM observability and debugging platform**

[![CI](https://github.com/ChuksForge/forge-observer/actions/workflows/ci.yml/badge.svg)](https://github.com/ChuksForge/forge-observer/actions/workflows/ci.yml)

ForgeObserver helps you observe and debug LLM applications, from individual model calls to production-level quality, cost and latency trends. It traces every model call, scores responses for hallucinations, compares prompt versions with statistics, runs evaluation suites that flag regressions, and alerts you when quality, cost or latency drifts. What Datadog does for backend services, it aims to do for LLM applications.

> **Project status:** ForgeObserver is an open-source engineering project with a working codebase, SDK, dashboard and browser-based demo. It runs in internal use at ChuksForge AI Solutions Ltd on a self-hosted Docker Compose deployment, averaging more than 3,000 spans a day. It has not been run as a hosted, multi-tenant service for outside customers. See [status and known limitations](#status-and-known-limitations) for what has and has not been verified.

```python
forge.init(api_key="fobs_...", project="prod-chatbot")
# Every Anthropic and OpenAI call is now traced.
```

## Live demo

**[Try the live demo](https://chuksforge.github.io/forge-observer/)**. It runs entirely in your browser with generated sample data, so there is nothing to install and no API key to set up.

Quick links: [Quickstart](#quickstart) · [Architecture](docs/architecture.md) · [Statistical methodology](docs/statistical-methodology.md) · [Design decisions](docs/design-decisions.md) · [SDK](docs/sdk.md) · [Known limitations](#status-and-known-limitations)

| | |
|---|---|
| ![Overview, light theme](docs/screenshots/overview.png) | ![Overview, dark theme](docs/screenshots/overview-dark.png) |
| **Overview (light, the default).** Requests, latency, cost and hallucination rate, with trends against the previous period. | **Overview (dark).** One click in the sidebar switches themes, and the choice is remembered. |
| ![Trace detail with hallucination check](docs/screenshots/trace-detail.png) | ![Prompt version compare](docs/screenshots/prompt-compare.png) |
| **Trace detail.** Prompt, response, per-detector hallucination scores and flagged claims, plus the span timeline. | **Prompt compare.** Two versions side by side with p-values and a verdict per metric. It says "mixed" when the evidence is mixed. |
| ![Prompt diff](docs/screenshots/prompt-diff.png) | ![Eval regression](docs/screenshots/eval-regression.png) |
| **Prompt diff.** Word-level changes plus the ones that alter behaviour: softened instructions, changed numbers, new variables. | **Eval regression.** Each run is compared with the previous one, with critical and warning regressions called out. |
| ![Alerts](docs/screenshots/alerts.png) | ![Guardrails](docs/screenshots/guardrails.png) |
| **Alerts.** Incidents with severity and notification status; rules with Slack, email and webhook channels. | **Guardrails.** Blocked requests, PII redactions and flags per day, with a violation breakdown. |

## Why ForgeObserver?

LLM applications are difficult to debug because model behaviour can change across prompt versions, model versions, input distributions and evaluation conditions.

ForgeObserver brings tracing, evaluation and statistical prompt comparison into one workflow. It is designed to make changes easier to inspect, regressions easier to detect and uncertainty harder to hide. When the evidence is insufficient, it says so. When metrics disagree, it reports a mixed result.

## What it does

ForgeObserver covers three jobs. **Observe** what your application does, **evaluate** whether a change made it better, and **control** cost and safety.

### Observe

- **Tracing.** A Python SDK patches the Anthropic and OpenAI clients (or use a decorator or context manager). Spans are batched and exported in the background to keep instrumentation off the application's request path.
- **Analytics.** Requests, latency, cost by model and day, token usage, error and hallucination rates, with period-over-period trends.
- **Hallucination scoring.** Each successful response is judged by a Claude model off the request path, producing a score, a severity band and the specific claims that were flagged.

### Evaluate

- **Prompt versioning.** A registry that keeps every version of a prompt with its content hash and parent, a diff that highlights behavioural changes, and a [statistical comparison](docs/statistical-methodology.md) between versions.
- **Evaluation.** Run suites of cases against a model, score accuracy, relevance and toxicity, and detect regressions against the previous run.

### Control

- **Alerting.** Rules on absolute values or change versus the previous window, incidents that open and resolve automatically, and Slack, email or webhook notifications.
- **Semantic response cache.** Repeated and near-duplicate questions are answered from the cache, which lowers cost and latency.
- **Guardrails.** Input and output checks with PII redaction and prompt-injection blocking, plus a violations view.

### Platform

- **Multi-tenancy.** Organizations and projects isolated by Postgres row-level security, API keys, plan limits and Stripe billing hooks.
- **Dashboard.** A sidebar layout with a global project switcher, responsive down to phones, in a light theme by default with a dark theme one click away.

## Quickstart

Pick the path that fits what you want to do.

### Path 1: Explore ForgeObserver

No installation and no API key.

1. Open the [live demo](https://chuksforge.github.io/forge-observer/).
2. On the Prompts screen, compare `support-bot` v3 with v4. The result is **mixed**: fewer hallucinations and errors, but higher latency.
3. Open a trace to see the hallucination check, then look at the eval regression and the alerts.
4. Try creating an alert rule, running an evaluation, or switching to the dark theme.

The data is synthetic, but the prompt diff, the statistical comparison and the eval regression rules follow the same logic as the backend (see [how the demo works](docs/design-decisions.md#how-the-live-demo-works)).

To build the demo yourself:

```bash
cd apps/web
npm install
npm run build:demo
npx serve demo-dist
```

### Path 2: Run ForgeObserver locally

Use this to inspect the real implementation running against Postgres and Redis.

**Prerequisites:** Docker and Docker Compose, and Node.js for the dashboard. Python 3.10+ is needed only for the SDK example and the tests. An Anthropic API key is optional (see step 6).

**1. Clone and configure**

```bash
git clone https://github.com/ChuksForge/forge-observer
cd forge-observer
cp .env.example .env
```

**2. Start the services and apply the schema**

```bash
make up
make db-init
# Main API:   http://localhost:8000    (docs at /docs)
# Ingest API: http://localhost:8001
```

**3. Fill every screen with sample data**

```bash
make seed-samples
```

This runs inside the worker container, so nothing is installed on your machine. It adds spans, prompts with version history, eval runs, alert rules, cache and guardrail data, and rebuilds the rollups. You do not need `make seed` first. Details are in [docs/sample-data.md](docs/sample-data.md).

**4. Run the dashboard**

The dashboard is not part of `docker-compose.yml`. Run it from `apps/web`:

```bash
cd apps/web
npm install
npm run dev          # http://localhost:3000
```

Leave the Clerk variables empty for local development (no sign-in). Type `prod-chatbot` into the **Project** box in the sidebar and press Enter to see the seeded data.

**5. Send a real trace (optional)**

This step runs on your machine, needs internet access, and makes a real Claude call that costs money.

```bash
make venv
export ANTHROPIC_API_KEY=sk-ant-...
make sdk-example
```

The trace appears under the project `example`. More SDK detail is in [docs/sdk.md](docs/sdk.md).

**6. Turn on live scoring and evaluation runs (optional)**

Seeded spans already carry hallucination scores. For new traces, scoring and evaluation runs happen in the `celery` and `beat` containers, which read `.env`. Put a real `ANTHROPIC_API_KEY` there and recreate them:

```bash
docker compose up -d --force-recreate celery beat
```

They call Claude, so they cost money. `ENABLE_ALERTING=false` (pausing alert evaluation) is the only feature flag the code reads. To try an evaluation, create a suite with the dataset path `data/eval_sets/sample_qa.jsonl`.

Commands, test targets and the project layout are in the [developer guide](docs/developer-guide.md).

## Architecture

```mermaid
flowchart LR
  subgraph client["Your application"]
    SDK["forge-sdk (Python)<br/>patches Anthropic and OpenAI clients"]
  end
  subgraph hot["Hot path (off the request path)"]
    ING["Ingest API :8001<br/>API key auth, validation,<br/>monthly cap (429)"]
    Q[("Redis<br/>span queue")]
  end
  subgraph async["Async processing"]
    WRK["Queue consumer<br/>batched inserts"]
    BEAT["Celery beat + workers<br/>rollups, hallucination scoring,<br/>alert evaluation, retention"]
  end
  DB[("PostgreSQL 16<br/>spans, hourly rollups,<br/>row-level security per org")]
  API["Dashboard API :8000<br/>FastAPI"]
  WEB["Dashboard :3000<br/>Next.js 14"]
  JUDGE["Claude (judge model)"]
  NOTIFY["Slack, email, webhooks"]
  STRIPE["Stripe"]
  SDK -- "POST /ingest/spans<br/>batched, async" --> ING
  ING --> Q --> WRK --> DB
  BEAT <--> DB
  BEAT -- "score responses" --> JUDGE
  BEAT -- "incidents" --> NOTIFY
  DB --> API --> WEB
  API <--> STRIPE
```

More detail, including the life of a trace and the scheduled jobs, is in [docs/architecture.md](docs/architecture.md). The reasoning behind the main choices (ingest kept off the request path, split-query analytics, database-enforced tenancy, a startup config guard, alerting that avoids false pages, honest statistics for prompt comparison) is in [docs/design-decisions.md](docs/design-decisions.md).

**Services**

| Service | Port | Purpose |
|---------|------|---------|
| `api` | 8000 | Dashboard read API (traces, analytics, evals, alerts, prompts, org, billing) |
| `ingest` | 8001 | SDK span ingestion, the hot path, kept off your application's request path |
| `worker` | n/a | Queue consumer that writes spans to Postgres, plus Celery scheduled jobs |
| `postgres` | 5432 | Primary datastore |
| `redis` | 6379 | Ingest queue and usage counters |
| `web` | 3000 | Next.js dashboard. Run from `apps/web`. |

## SDK usage

```python
import forge_sdk as forge

forge.init(api_key="fobs_your_key", project="prod-chatbot")

# Auto-instrumentation: all anthropic and openai calls are traced automatically
import anthropic
client = anthropic.Anthropic()
response = client.messages.create(
    model="claude-haiku-4-5",
    max_tokens=256,
    messages=[{"role": "user", "content": "Hello"}],
)

# Manual span for custom steps
with forge.start_span("rag_retrieval") as span:
    span.metadata["index"] = "products_v3"
    docs = vector_store.search(query)
```

The decorator form, flushing in short scripts and prompt-version tagging are in [docs/sdk.md](docs/sdk.md).

## Statistical methodology

Prompt comparison is the part of ForgeObserver that makes claims about evidence, so its method is documented in full in [docs/statistical-methodology.md](docs/statistical-methodology.md). In brief:

| Metric | Test | p-value |
|--------|------|---------|
| Hallucination rate, error rate | Two-proportion z-test | Shown |
| Average latency, average cost | Welch-style normal approximation (unequal-variance standard error, normal distribution; not a t-test) | Shown |
| p50 latency, p95 latency, average tokens | None (delta only) | Not shown |

- Two-sided, alpha 0.05, at least 30 observations per version (adjustable) or the verdict is `insufficient_data`.
- No multiple-comparison correction and no confidence intervals.
- Traces are not randomised between versions, so a significant difference does not prove the prompt caused it.

The methodology page also explains why percentiles and token counts are delta only, how each verdict is decided, and includes a worked example from the sample data.

---

## Status and known limitations

ForgeObserver is a complete, working codebase. It is not a hosted product. It runs in internal use at ChuksForge AI Solutions Ltd on a self-hosted Docker Compose deployment, averaging more than 3,000 spans a day, and it has not been run as a multi-tenant service for outside customers. Here is exactly where it stands.

**What has and has not been verified**

- The backend has about 700 test functions across 38 files (unit and integration, including tenant isolation). The integration tests need a Postgres database.
- The backend and dashboard have been run end to end together in internal use. The dashboard also type-checks under `strict`, every screen was exercised in a real browser against a mock API, and CI runs the type-check and build on every push.
- Multi-tenant operation and hosted deployment have not been exercised with outside customers.
- The live demo uses synthetic data.

**Known limitations**

- **Python SDK only.** There is no TypeScript or other-language SDK yet.
- **Hallucination scoring costs money in proportion to traffic.** Every successful response is judged by a Claude model, with no sampling. The default judge model is `claude-haiku-4-5` and is configurable with `FORGE_JUDGE_MODEL`. The default settings cap scoring at roughly 864,000 spans a month. This is a calculation and not a measured benchmark: 10 spans per run (`FORGE_SCORING_BATCH_SIZE`), one run every 30 seconds, over a 30-day month (10 x 2 x 60 x 24 x 30). It assumes each run finishes within its interval and ignores judge API latency and rate limits.
- **One platform LLM key.** Scoring and evaluation use a single `ANTHROPIC_API_KEY`. There is no bring-your-own-key option per organization.
- **Approximate p95 on long windows.** For windows over two hours, the overview's p95 is the highest hourly p95, which is an upper bound. The overview shows average and p95 only (p99 exists as an alert metric).
- **Evaluation datasets are server-side files.** Suites reference a path such as `data/eval_sets/sample_qa.jsonl`; there is no upload endpoint or UI.
- **Small residual data-loss window.** The queue consumer removes a batch from Redis before writing it. A hard kill at that moment loses up to 50 spans, and losing Redis loses spans that were only queued. See [incidents.md](docs/runbooks/incidents.md).
- **Prompt comparison is observational.** Versions are compared on the traces that happened to run with each, not on randomised traffic, so differences can reflect timing as well as the prompt.

---

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Backend API | FastAPI, Python 3.12 |
| Queue | Redis (list-based, Celery beat for cron) |
| Primary DB | PostgreSQL 16 |
| Analytics DB | PostgreSQL + partitioning (ClickHouse migration path documented) |
| Worker | Async Python consumer + Celery |
| Frontend | Next.js 14, Tailwind CSS |
| SDK | Pure Python, zero required deps beyond httpx |
| Infra | Docker Compose |
| Monitoring | Prometheus + Grafana |
| CI | GitHub Actions |

---

## Contributing

Issues and pull requests are welcome. Before opening a pull request, run:

```bash
python tests/seed/test_seed_samples.py        # seed scripts against the schema, no database needed
make test                                     # backend suite (run `make venv` once; the Postgres tests need the compose database up)
cd apps/web && npm run type-check && npm run build   # dashboard
```

CI runs the lint, dashboard and test jobs on every push. By contributing you agree that your contribution is licensed under the MIT License. Commands and the project layout are in the [developer guide](docs/developer-guide.md).

## License

Open source under the [MIT License](LICENSE). Copyright (c) 2026 Christian Chukwuka, ChuksForge AI Solutions Ltd.

You can use, modify and distribute ForgeObserver, including commercially, as long as the copyright and license notice stay with it.

Built by [Christian Chukwuka](https://chuksforge.github.io) at ChuksForge AI Solutions Ltd. [GitHub](https://github.com/ChuksForge)
