# forge-sdk

**ForgeObserver Python SDK** — zero-config LLM observability for production AI systems.

One line of setup. Every LLM call traced automatically.

---

## Installation

```bash
pip install forge-sdk

# With provider auto-instrumentation
pip install "forge-sdk[anthropic]"
pip install "forge-sdk[openai]"
pip install "forge-sdk[all]"      # both
```

---

## Quickstart

```python
import anthropic
import forge_sdk as forge

# Initialize once at startup
forge.init(
    api_key="fobs_your_key_here",
    project="prod-chatbot",
)

# All subsequent LLM calls are automatically traced
client = anthropic.Anthropic()
response = client.messages.create(
    model="claude-haiku-4-5",
    max_tokens=256,
    messages=[{"role": "user", "content": "What is LLM observability?"}]
)
# → Span captured: model, tokens, latency, cost, prompt, response
```

That's it. Every call to `client.messages.create()` now produces a trace in ForgeObserver.

---

## Configuration

| Parameter | Env Variable | Default | Description |
|-----------|-------------|---------|-------------|
| `api_key` | `FORGE_API_KEY` | required | Your ForgeObserver API key |
| `project` | `FORGE_PROJECT` | `"default"` | Project/application name |
| `ingest_url` | `FORGE_INGEST_URL` | `https://api.forgeobserver.io` | Ingest endpoint URL |
| `debug` | `FORGE_DEBUG` | `false` | Print spans to stderr |
| `auto_patch` | — | `true` | Auto-instrument LLM provider clients |
| `enabled` | `FORGE_ENABLED` | `true` | Master kill switch |

---

## Authentication and projects (enforced mode)

When the server runs with `FORGE_AUTH_MODE=enforced`, create an API key in the dashboard
(Settings > API keys) and set both values:

```python
forge.init(api_key="fobs_...", project="acme_chat")     # project = the project KEY shown in Settings
```

The key is bound to one project. Spans naming a different project are rejected with HTTP 403, and
prompt registration or cache calls for another project get 403/404. If the monthly trace limit of
your plan is reached, ingest answers 429 and the SDK drops those spans without retrying.

## Prompt versioning

Declare the prompt text you are running and tag traces with the returned handle. ForgeObserver
keeps the version history, diffs versions, and compares their hallucination rate, latency,
error rate and cost.

```python
pv = forge.prompt("support-bot", "You are a support agent. Answer in {{language}}.")

@forge.trace(prompt_version=pv)          # tag one function's spans
def answer(question: str) -> str: ...

with forge.use_prompt(pv):               # or tag everything in the block,
    client.messages.create(...)          # including auto-instrumented provider calls

system_prompt = pv.render(language="French")
```

`forge.prompt()` is designed not to block or raise. The version id is computed locally from the
content, and registration is sent from a background thread, with failures logged (set `FORGE_API_URL` or `api_url=`).
Calling it on every request is fine: each distinct content is registered once per process.
Optional arguments: `version="2.3"` (otherwise `v1`, `v2`, ...), `parent_version=`, `description=`.

## Guardrails, routing and caching

```python
# Guardrails: run synchronously around the call
guard = forge.Guard(forge.GuardrailConfig(input_pii="redact", injection="block",
                                          output_schema={"type": "object", "required": ["answer"]}))

@guard.protect                       # blocked input never reaches the LLM
def ask(prompt: str) -> str: ...     # raises forge.GuardrailViolation on a blocked check

# Routing: rules are data (dict or JSON file), first match wins
router = forge.Router.from_file("routing.json")
decision = router.route(prompt, system_prompt=SYSTEM)     # decision.model, .provider, .savings_usd

# Semantic cache: server-side pgvector by default, fails open
cache = forge.get_instance().semantic_cache(threshold=0.92, ttl_seconds=3600)
text = cache.get_or_call(lambda: call_llm(prompt), prompt=prompt, model=decision.model,
                         system_prompt=SYSTEM)
```

All three record what they did on the current trace span (`span.metadata["guardrails"]`,
`["routing"]`, `["cache"]`), never the text involved. See `docs/runbooks/routing-caching-guardrails.md`.

## Manual Instrumentation

### @forge.trace decorator

```python
@forge.trace(name="summarize_document", model="claude-sonnet-4")
def summarize(text: str) -> str:
    response = client.messages.create(...)
    return response.content[0].text

# Async works the same way
@forge.trace(name="async_summarize")
async def async_summarize(text: str) -> str:
    response = await async_client.messages.create(...)
    return response.content[0].text
```

### Context manager

```python
with forge.start_span("rag_retrieval") as span:
    span.metadata["doc_count"] = 42
    span.metadata["index"] = "products_v3"
    results = vector_store.search(query)
    span.response = f"Retrieved {len(results)} documents"
```

### Chained traces (same trace_id across calls)

```python
# All spans inside the outer context share the same trace_id
with forge.start_span("full_rag_pipeline") as root:
    with forge.start_span("retrieval") as retrieval_span:
        docs = retrieve(query)

    with forge.start_span("generation") as gen_span:
        answer = generate(query, docs)
        # retrieval_span.trace_id == gen_span.trace_id == root.trace_id ✓
```

### Log correlation

```python
import logging
logger = logging.getLogger(__name__)

def my_function():
    # Inject trace_id into every log line for correlation
    logger.info("Processing request", extra={"trace_id": forge.current_trace_id()})
```

---

## Supported Providers

| Provider | Auto-instrumented | Manual |
|----------|------------------|--------|
| Anthropic | ✅ sync + async | ✅ |
| OpenAI | ✅ sync + async | ✅ |
| LiteLLM | coming soon | ✅ |
| LangChain | coming soon | ✅ |

---

## Flush on exit (scripts)

For short-lived scripts, flush remaining spans before process exit:

```python
import asyncio
import forge_sdk as forge

forge.init(api_key="...", project="batch-job")

# ... do work ...

# Flush remaining buffered spans
asyncio.run(forge.flush())
```

---

## Disable in tests

```python
# Option 1: environment variable
FORGE_ENABLED=false pytest

# Option 2: in conftest.py
import forge_sdk as forge
forge.init(api_key="test", project="test", enabled=False)
```
