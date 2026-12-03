# Evaluation Pipeline Runbook

## Apply the migration
```bash
make db-migrate-004      # creates eval_cases + indexes (idempotent)
docker compose restart worker
```

## Run an eval from the CLI
```bash
export ANTHROPIC_API_KEY=sk-ant-...
python scripts/run_evals.py --project prod-chatbot --suite qa_v1 \
    --dataset data/eval_sets/sample_qa.jsonl --prompt-version v1
```
The suite is created on first use. Re-run after changing a prompt or model with a new
`--prompt-version`; the second run is compared with the first and regressions are printed.
Exit code is 1 on regressions or when pass rate is below `--fail-under`, so it can gate CI.

## Run via the API
```bash
curl -X POST localhost:8000/api/v1/evals/suites -H 'content-type: application/json' \
  -d '{"project_id":"prod-chatbot","name":"qa_v1","dataset_path":"data/eval_sets/sample_qa.jsonl"}'
curl -X POST localhost:8000/api/v1/evals/runs -H 'content-type: application/json' \
  -d '{"suite_id":"<id>","project_id":"prod-chatbot","prompt_version":"v1"}'
curl "localhost:8000/api/v1/evals/runs?project_id=prod-chatbot"
curl localhost:8000/api/v1/evals/runs/<run_id>/regression
```

## Dataset format (JSONL, one case per line)
`{"id": "qa_001", "prompt": "...", "expected_output": "...", "tags": ["rag"], "difficulty": "easy"}`
`id` and `prompt` are required. Without `expected_output` a case skips the accuracy judge.

## Metrics and thresholds
| Metric | How | Pass rule (env override) |
|---|---|---|
| accuracy | LLM-as-judge vs expected_output | >= 0.8 (`FORGE_EVAL_ACCURACY_THRESHOLD`) |
| relevance | prompt keyword coverage x length factor | >= 0.6 (`FORGE_EVAL_RELEVANCE_THRESHOLD`), informational |
| toxicity | pattern classifier | < 0.3 (`FORGE_EVAL_TOXICITY_THRESHOLD`) |

A case passes when it has no error, accuracy (if scored) meets the threshold, and toxicity is clean.
Relevance is reported but does not gate a case.

## Regression rules
Compared with the most recent completed run of the same suite:
- accuracy, relevance, pass_rate: relative drop > 10% (`FORGE_EVAL_REGRESSION_THRESHOLD`); critical beyond 20%
- avg_latency_ms: relative rise > 30% (`FORGE_EVAL_LATENCY_REGRESSION_THRESHOLD`); critical beyond 60%

## Troubleshooting
- Every case errors with a 401/403: check `ANTHROPIC_API_KEY` is set for the worker/CLI process.
- `relation "eval_cases" does not exist`: run `make db-migrate-004`.
- Runs stuck in `running`: the worker died mid-run; re-trigger. A run that raises is marked `failed`.
