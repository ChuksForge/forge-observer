# Runbook: Routing, caching, guardrails

## Requirements

- Migration `007_phase7_cache.sql` needs the **pgvector** extension. Compose and CI now use
  `pgvector/pgvector:pg16`. That image is Debian-based, the old one was Alpine: do not reuse an
  existing Alpine data volume (collation differences). In dev run `make db-reset`; elsewhere
  dump and restore. Managed Postgres (Railway, Supabase, Neon) ships pgvector: run
  `CREATE EXTENSION vector`.
- `make db-migrate-007` (idempotent; also run by `make db-init`).
- `make test-postgres` runs the Postgres-backed tests in a throwaway pgvector container.

## Guardrails (`packages/guardrails`)

Per check an action of `off`, `flag`, `redact` (PII only) or `block`.

| Check | Default | Notes |
|---|---|---|
| Input PII | redact | email, phone, card (Luhn), SSN, IBAN (mod 97), IPv4, labelled BVN/NIN, API keys, JWT, private keys |
| Prompt injection | block at score >= 0.6, flag at >= 0.3 | heuristic phrase patterns |
| Output PII | redact | same detectors |
| Output schema | off until `output_schema` is set | JSON-Schema subset, tolerates ```json fences |
| Content policy | off until set | blocked terms, regexes, max length |

Limits worth knowing:
- PII detection finds well-formed identifiers. It does not find names or addresses.
- Injection detection is a tripwire for common phrasings. It misses paraphrased, encoded and
  non-English attempts. Also keep untrusted text out of the system prompt and limit tool access.
- Findings and span metadata hold kinds and counts, never the matched text.
- Blocked input raises `GuardrailViolation` before the LLM is called.

## Routing (`packages/routing`)

Rules are data (dict or JSON), first match wins, all conditions in a rule must hold:
`input_tokens_lt/lte/gt/gte`, `prompt_contains`, `prompt_matches`, `metadata_equals`,
`requested_model`. A rule targets one `model` or picks the `cheapest_of` several using the pricing
table; models without pricing are skipped. Invalid configs fail at load with a specific message.

Token counts are estimates (tiktoken if installed, else about 4 characters per token), so
thresholds are approximate. `savings_usd` compares estimated cost against the requested model (or
the default). It is a routing estimate, not billing.

## Caching (`packages/caching`)

- Entries are scoped by project, model, system prompt and namespace.
- Lookup: exact prompt hash, then nearest neighbour by cosine at or above the threshold
  (default 0.92). A candidate must also contain the same numbers and the same negation words, which
  prevents "refund 500" being answered with the "refund 5000" response.
- The default `HashingEmbedder` is lexical: it behaves like a fuzzy exact-match cache (light
  rewordings and trailing text hit; paraphrases with different words do not). For paraphrase
  matching use `SentenceTransformerEmbedder`, which is 384-dim, so the `vector(256)` column in
  migration 007 must change first, and tune the threshold on your own traffic.
- Do not cache answers that depend on the user, time, or tool output. Cached prompts and responses
  are plain text in Postgres: redact PII first (run the guard before the cache).
- The SDK client fails open: a timeout or error is a miss, and lookups pause for 30 s after a failure.
- Stats: `GET /api/v1/cache/stats?project_id=` gives entries, hits and estimated savings;
  `DELETE /api/v1/cache?project_id=` purges. Expired entries are removed occasionally during writes.
- Scale: exact-distance search is fine to roughly 100k entries per scope. Beyond that add the HNSW
  index noted in the migration and check recall with the scope filter.

## Troubleshooting

- `extension "vector" is not available`: the Postgres image lacks pgvector (see Requirements).
- Hit rate near zero: the default embedder will not match paraphrases (see above), or the system
  prompt differs per call (it is part of the cache scope).
- Wrong cached answer: raise the threshold, put the differing detail in `namespace`, or exclude that
  call from caching with `cacheable=`.
