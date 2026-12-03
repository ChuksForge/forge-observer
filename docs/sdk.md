# Python SDK

`forge-sdk` traces model calls with one line of setup. Spans are batched and exported in the background to keep instrumentation off the application's request path. The limits of that delivery are described under [Delivery behavior](#delivery-behavior).

## Install

From a checkout of this repository:

```bash
make install-sdk     # pip install -e packages/sdk/python
```

## Auto-instrumentation

```python
import forge_sdk as forge

forge.init(
    api_key="fobs_your_key",
    project="prod-chatbot",
    debug=True,          # print spans to stderr locally
)

# All anthropic and openai calls are traced automatically
import anthropic
client = anthropic.Anthropic()
response = client.messages.create(
    model="claude-haiku-4-5",
    max_tokens=256,
    messages=[{"role": "user", "content": "Hello"}],
)
```

## Manual spans for custom steps

```python
with forge.start_span("rag_retrieval") as span:
    span.metadata["index"] = "products_v3"
    docs = vector_store.search(query)
```

## Decorator for functions

```python
@forge.trace(name="summarize", model="claude-sonnet-4")
def summarize(text: str) -> str:
    return client.messages.create(...).content[0].text
```

## Flush before process exit

Short scripts should flush before exiting so the last batch is sent:

```python
import asyncio
asyncio.run(forge.flush())
```

## Delivery behavior

Delivery is best effort, and these are the limits to know about:

- **Buffering.** Spans wait in an in-memory buffer with no size limit. A flush happens when 10 spans have accumulated or 5 seconds have passed since the last flush. The time check runs when a span completes, so a quiet process can hold spans longer than 5 seconds.
- **Retries and drops.** A network error or 5xx response is retried up to 3 times with exponential backoff, using a 10 second timeout. After that the batch is dropped. A 4xx response (for example 429 when the plan cap is reached) is dropped without retrying.
- **Shutdown.** A best-effort flush runs when the interpreter exits, with a 5 second timeout. A hard kill loses unsent spans, and so does `forge.flush()` never being called in a script that exits abnormally.
- **Event loops.** In an asyncio program the export is scheduled as a background task. When spans are created in code with no running event loop, the export runs on the calling thread, so the call that triggers a flush waits for the POST, up to the timeout plus retries.

This describes the code in `packages/tracing/` and has not been load-tested.

## Running the end-to-end example

```bash
make venv
export ANTHROPIC_API_KEY=sk-ant-...
make sdk-example
# Makes a real Claude call and traces it through the full pipeline.
# Verify: make db-shell, then SELECT * FROM spans LIMIT 5;
```

The example reports to a project called `example`. In the dashboard, type `example` into the **Project** box in the sidebar and press Enter.

## Prompt versions

Tag calls with a registered prompt version, using `@forge.trace(prompt_version=pv)` or `with forge.use_prompt(pv):`, and spans carry a `prompt_version`. That tag is what makes [prompt comparison](statistical-methodology.md) possible. See [runbooks/prompts.md](runbooks/prompts.md).
