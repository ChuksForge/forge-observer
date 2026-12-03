# Sample data

Two ways to fill the dashboard: load a ready-made data set with one command, or create things by hand and watch them appear.

## One command

With the stack running (`make up`, `make db-init`):

```bash
make seed-samples
```

It runs inside the `worker` container (nothing to install on your machine) and then rebuilds the hourly rollups. You do not need to run `make seed` first, and running it again adds nothing because every row has a fixed id. For fresh timestamps, reset and start over:

```bash
make down-v && make up && make db-init && make seed-samples
```

It writes the following. Choose project **`prod-chatbot`** in the sidebar (`rag-pipeline` and `code-assistant` also have prompts and traces).

| Screen | What you get | What to try |
|--------|--------------|-------------|
| **Overview** | About 2,600 traces over five days in three projects | Switch the window between 24 hours and 7 days |
| **Traces** | Every trace has its prompt, response and system prompt; scored ones have a hallucination breakdown | Filter by **Flagged**, open a trace, read the flagged claims |
| **Prompts** | `support-bot` (4 versions), `doc-summarizer` (3), `sql-agent-system` (2), each with a parent chain and the traces that used it | Open `support-bot`, then compare v2 with v3 and v3 with v4, and read the Diff tab |
| **Evals** | 2 suites, 8 completed runs of 10 cases each, with regressions | Open the run with the red `critical` badge; compare it with the one before |
| **Alerts** | 5 rules (one paused) and 4 resolved incidents | Rules tab, then **Check rules now (dry run)** on the Incidents tab |
| **Cache** | FAQ traffic with hits and misses, plus 30 stored entries | Hit rate climbs over the five days as the cache warms up |
| **Guardrails** | PII redactions, 11 blocked prompt-injection attempts and a few output flags | Violations table, filter by blocked only |

The prompt story is deliberate and is checked by a test, using the repository's own comparison code. In `support-bot`:

| Version | Hallucination rate | Error rate | Average latency |
|---------|--------------------|------------|-----------------|
| v1 | 13.1% | 4.4% | 1,126 ms |
| v2 | 7.1% (improved) | 4.4% | 1,131 ms |
| v3 | 9.9% | 9.7% (regressed) | 1,091 ms |
| v4 | 2.0% (improved) | 4.2% (improved) | 1,342 ms (slower) |

So v1 to v2 is **improved**, v2 to v3 is **regressed**, and v3 to v4 is **mixed**: fewer hallucinations and errors, but slower.

Things to know:

- The Slack, email and webhook targets on the sample rules are placeholders, so notifications will show as failed. That is expected.
- The rule "Error rate above 2% (24h)" is real and active. The alert engine runs every minute and will probably open its own incident for it. That is the live pipeline working.
- Past eval runs are data only. Pressing **Run evaluation** calls Claude and needs `ANTHROPIC_API_KEY` in `.env` (see the README).

## Create things by hand

### Prompts (no API key needed)

Register two versions through the API (use your API port; the examples use 8000):

```bash
API=http://localhost:8000

curl -s -X POST $API/api/v1/prompts/register -H 'Content-Type: application/json' -d '{
  "project_id": "prod-chatbot",
  "name": "refund-bot",
  "content": "You are a refunds assistant for Acme.\nAnswer in {{language}}.\nKeep answers under 100 words.\nAlways cite the refund policy article.",
  "description": "First version"
}'

curl -s -X POST $API/api/v1/prompts/register -H 'Content-Type: application/json' -d '{
  "project_id": "prod-chatbot",
  "name": "refund-bot",
  "parent_version": "v1",
  "content": "You are a refunds assistant for Acme.\nAnswer in {{language}}.\nKeep answers under 80 words.\nTry to cite the refund policy article.\nDo not promise refunds.",
  "description": "Shorter, softer citation rule, no promises"
}'
```

Then open **Prompts, then refund-bot, then the Diff tab**. It should list the softened instruction, the changed number (100 to 80) and the new "do not" line. Registering identical content again returns the existing version instead of creating a new one. The request rejects unknown fields, so use exactly these names.

Compare needs traces that ran with each version. The repo has a script that does the whole thing through the real SDK and ingest path, with a simulated model and no API key. It runs on your machine, so it needs the Python environment (`make venv`):

```bash
make venv
FORGE_API_URL=http://localhost:8000 .venv/bin/python scripts/prompt_versioning_example.py
```

It uses the project `prompt-demo`. Type that name into the sidebar.

### Evals

In **Evals, then New suite**, enter:

- Name: `LLM concepts QA`
- Description: `Ten reference questions on RAG and evaluation`
- Dataset path: `data/eval_sets/sample_qa.jsonl`

**Run evaluation** needs `ANTHROPIC_API_KEY` in `.env`, with `celery` and `beat` recreated afterwards (`docker compose up -d --force-recreate celery beat`). It makes about two model calls per case, so a ten-case run costs a few cents.

### Alerts

In **Alerts, then Rules, then New rule**, this one should fire within a couple of minutes:

| Field | Value |
|-------|-------|
| Name | `Slow responses` |
| Metric | Average latency |
| Mode | Absolute value |
| Fire when | `>` `100` (milliseconds) |
| Window | `1440` minutes |
| Minimum samples | `5` |
| Severity | `warning` |
| Notify through | webhook, `https://example.com/hook` |

Use **Check rules now (dry run)** on the Incidents tab to see what would fire without waiting. The notification will fail because the URL is a placeholder, which shows up as a `failed` badge on the incident.

### Cache and guardrails

These screens read from trace metadata written by the SDK's cache and guard wrappers around a real application, so there is nothing to type in. `make seed-samples` is the way to fill them. `scripts/controls_example.py` demonstrates the guard, router and cache in the console with a fake model, but keeps everything in memory, so it does not populate the dashboard.

## How the data is made

`scripts/seed_samples.py` uses the repository's own functions for version ids, content hashes and cache embeddings, so the rows match what the real pipeline writes. The tests in `tests/seed/` check every statement against the migrations without a database (columns, required fields, conflict targets) and run the script against a fake connection. They run with `python tests/seed/test_seed_samples.py` or with pytest.
