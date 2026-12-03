# Runbook: Prompt versioning

## Model

- A **prompt** is a name inside a project (`support-bot`). A **version** is one piece of text
  under that name.
- Versions are **content-addressed**: the same text (ignoring line endings and trailing
  whitespace) under the same name is the same version. Changing case or inner whitespace
  creates a new version.
- The version **id** is a UUIDv5 of `(project_id, name, content_hash)`. The SDK computes it
  locally and tags spans with it (`spans.prompt_version`), so tracing never waits for
  registration. The server recomputes the id on registration.
- **Lineage**: each new version's parent is the previous latest version of that name, unless
  `parent_version` is given. Re-registering old text (a revert) returns the old version and
  does not add a new row.
- **Labels**: `v1, v2, ...` are assigned automatically in registration order. Pass
  `version="2.3"` for your own label. A label cannot be reused for different content (409).

## Apply the migration

```bash
make db-migrate-006        # idempotent; also run by `make db-init`
```

It adds `version_seq`, `variables`, `description`, unique indexes on
`(project, name, content_hash)` and `(project, name, version_seq)`, and
`idx_spans_prompt_version` for the comparison queries. Existing `prompt_versions` rows are
numbered by creation time.

## API

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/prompts/register` | Register a version (idempotent) |
| `GET /api/v1/prompts?project_id=` | Prompts with latest version and trace counts |
| `GET /api/v1/prompts/{name}/versions?project_id=` | History, lineage, usage per version |
| `GET /api/v1/prompts/{name}/diff?project_id=&from=&to=` | Semantic diff |
| `GET /api/v1/prompts/{name}/compare?project_id=&base=&candidate=` | Metric deltas |
| `GET /api/v1/prompt-versions/{id}` | One version with content |
| `GET /api/v1/prompt-versions/{id}/traces` | Traces that used it |

`from`, `to`, `base` and `candidate` accept a label (`v2`), an id, or `latest`.
`compare` also takes `window_hours` and `min_samples` (default 30).

## Reading a comparison

- Only `llm` spans are counted.
- Hallucination rate = spans with score >= 0.5 divided by **scored** spans. Spans the scorer
  has not reached yet are not counted as clean. (The Overview endpoints still count unscored
  spans as 0; the two will differ until scoring catches up.)
- Rates use a two-proportion z-test, latency and cost use a Welch-style normal approximation (not a t-test). p50, p95 and tokens
  are shown as deltas only.
- Below `min_samples` traces on either side the verdict is `insufficient_data`; an
  improvement is never claimed from a handful of traces.
- `overall` is `mixed` when one tracked metric improved and another regressed.
- Traces are not randomised between versions. If two versions ran at different times or on
  different traffic, a significant difference can come from the traffic, not the prompt. Use
  `window_hours`, or run both versions side by side, when that matters.

## Semantic diff

Works on sentences and list items, not raw lines. It reports modified, added, removed, moved
and cosmetic changes, plus signals: instruction softened or strengthened (`must` -> `may`),
negation changed, numbers changed, template variables added or removed. Reworded lines are
paired by lexical similarity by default. Set `FORGE_VERSIONING_EMBEDDINGS=true` (needs
`sentence-transformers`) to pair them by embedding similarity instead.

## Troubleshooting

- **Traces show a prompt version id but no version row**: registration has not arrived
  (API unreachable from the app, wrong `FORGE_API_URL`, or the SDK process exited first).
  Traces join automatically once the version is registered. Call `await forge.flush()` before
  exit in short scripts.
- **409 on register**: that label already belongs to different content. Use a new label or
  omit `version`.
- **Comparison says `insufficient_data`**: lower `min_samples` only if you accept the noise.
