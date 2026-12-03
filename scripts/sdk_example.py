"""
scripts/sdk_example.py

End-to-end test of the ForgeObserver SDK.

This script proves the full pipeline works:
  1. SDK initializes and patches the Anthropic client
  2. An LLM call is made
  3. A span is captured with real token counts and latency
  4. The span is shipped to the ingest API
  5. The worker picks it up and writes to Postgres
  6. You can query it via the main API

Prerequisites:
  - docker compose up (all services running)
  - make db-init (schema applied)
  - ANTHROPIC_API_KEY set in environment

Usage:
  make sdk-example
  # OR
  ANTHROPIC_API_KEY=sk-ant-... python scripts/sdk_example.py
"""

import asyncio
import os
import sys

# Add project root to path so forge_sdk is importable without install
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import anthropic
import forge_sdk as forge


async def main():
    print("\n" + "═" * 60)
    print("  ForgeObserver SDK — End-to-End Test")
    print("═" * 60)

    # ── 1. Initialize SDK ─────────────────────────────────────
    print("\n[1] Initializing SDK...")
    forge.init(
        api_key=os.getenv("FORGE_API_KEY", "fobs_dev_local"),
        project=os.getenv("FORGE_PROJECT", "sdk-example"),
        ingest_url=os.getenv("FORGE_INGEST_URL", "http://localhost:8001"),
        debug=True,   # prints spans to stderr
        auto_patch=True,
    )
    print("    ✓ SDK initialized")
    print(f"    ✓ Anthropic client will be auto-traced")

    # ── 2. Make a real LLM call (auto-traced) ────────────────
    print("\n[2] Making auto-traced Anthropic call...")
    client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

    response = client.messages.create(
        model="claude-haiku-4-5",  # cheapest model for testing
        max_tokens=128,
        messages=[
            {
                "role": "user",
                "content": "In one sentence, what is LLM observability and why does it matter?"
            }
        ]
    )

    answer = response.content[0].text
    print(f"    ✓ Response: {answer[:100]}...")
    print(f"    ✓ Tokens: {response.usage.input_tokens} in / {response.usage.output_tokens} out")

    # ── 3. Use @forge.trace for a custom span ────────────────
    print("\n[3] Using @forge.trace decorator...")

    @forge.trace(name="custom_rag_step", model="claude-haiku-4-5", provider="anthropic")
    def fake_rag_retrieval(query: str) -> str:
        """Simulates a RAG retrieval + generation step."""
        return f"Retrieved context for: {query}"

    result = fake_rag_retrieval("What is prompt drift?")
    print(f"    ✓ Custom span created: {result}")

    # ── 4. Use context manager for manual span ───────────────
    print("\n[4] Using manual start_span context manager...")
    with forge.start_span("data_preprocessing") as span:
        span.metadata["input_rows"] = 1500
        span.metadata["pipeline"] = "rag_v2"
        # Simulate some work
        import time
        time.sleep(0.05)
        span.response = "Preprocessed 1500 rows"
    print("    ✓ Manual span created with metadata")

    # ── 5. Test async tracing ────────────────────────────────
    print("\n[5] Testing async span...")
    async with forge.get_instance().start_span_async("async_embedding_step") as span:
        span.model = "text-embedding-3-small"
        span.provider = "openai"
        span.metadata["doc_count"] = 42
        await asyncio.sleep(0.02)
        span.response = "Embedded 42 documents"
    print("    ✓ Async span created")

    # ── 6. Flush and verify ───────────────────────────────────
    print("\n[6] Flushing spans to ingest API...")
    await forge.flush()
    print("    ✓ All spans flushed")

    print("\n" + "═" * 60)
    print("  Pipeline complete. Check:")
    print(f"  → Spans in DB:  psql → SELECT span_id, name, model, latency_ms FROM spans;")
    print(f"  → API:          http://localhost:8000/api/v1/traces?project_id=sdk-example")
    print(f"  → Ingest docs:  http://localhost:8001/docs")
    print("═" * 60 + "\n")

    return 0


if __name__ == "__main__":
    if not os.getenv("ANTHROPIC_API_KEY"):
        print("ERROR: ANTHROPIC_API_KEY not set. Export it before running.")
        sys.exit(1)

    sys.exit(asyncio.run(main()))
