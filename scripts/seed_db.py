"""
scripts/seed_db.py

Seeds the database with realistic sample data for local development.

Creates:
  - 3 projects (prod-chatbot, rag-pipeline, code-assistant), each with key = slug
  - 100 sample spans per project (300 total) over the last 24 hours, across 4 models, with hallucination and
    relevance scores already filled in

The hourly rollups that the dashboard charts read are built by scripts/backfill_metrics.py; `make seed` runs both.

Usage:
    make seed
    # or, inside a container or an environment with asyncpg:
    python scripts/seed_db.py && python scripts/backfill_metrics.py --hours 24

Projects are created once. Every run adds another 300 spans (span ids are random), so run it once, or
`make down-v && make up && make db-init` first for a clean slate.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import sys
import uuid
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://forge:forge@localhost:5432/forge_obs")

MODELS = [
    ("claude-sonnet-4-20250514", "anthropic", 0.003, 0.015),
    ("claude-haiku-4-5",         "anthropic", 0.0008, 0.004),
    ("gpt-4o",                   "openai",    0.005,  0.015),
    ("gpt-4o-mini",              "openai",    0.00015, 0.0006),
]

PROJECTS = [
    ("prod-chatbot",   "Production customer support chatbot"),
    ("rag-pipeline",   "Internal document Q&A pipeline"),
    ("code-assistant", "Developer coding assistant"),
]

SAMPLE_PROMPTS = [
    '[{"role":"user","content":"Summarize the key points from this support ticket and suggest a resolution."}]',
    '[{"role":"user","content":"What are the main differences between REST and GraphQL APIs?"}]',
    '[{"role":"user","content":"Explain the concept of retrieval-augmented generation in simple terms."}]',
    '[{"role":"user","content":"Review this code snippet and identify any potential bugs or improvements."}]',
    '[{"role":"user","content":"Draft a professional email declining a meeting request politely."}]',
    '[{"role":"system","content":"You are a helpful assistant."},{"role":"user","content":"How do I implement rate limiting in FastAPI?"}]',
]

SAMPLE_RESPONSES = [
    "Based on the analysis, the key issue appears to be a configuration mismatch. I recommend updating the settings as follows...",
    "REST and GraphQL differ primarily in how data is fetched. REST uses fixed endpoints while GraphQL allows flexible queries...",
    "RAG combines a retrieval system with a generative model. When a query arrives, relevant documents are fetched first, then passed to the LLM as context...",
    "I've reviewed the code and found two potential issues: First, the error handling on line 23 doesn't account for network timeouts...",
    "Subject: Unable to attend scheduled meeting\n\nThank you for the invitation. Unfortunately I have a prior commitment at that time...",
    "To implement rate limiting in FastAPI, use the slowapi library which integrates with Limiter...",
]


def random_span(project_id: str, hours_ago: float) -> dict:
    model, provider, i_price, o_price = random.choice(MODELS)
    input_tokens  = random.randint(100, 2500)
    output_tokens = random.randint(50,  800)
    total_tokens  = input_tokens + output_tokens
    latency_ms    = random.randint(200, 4500)
    cost_usd      = round((input_tokens / 1000) * i_price + (output_tokens / 1000) * o_price, 8)
    hallucination = round(random.betavariate(2, 8), 4)   # skewed low (most are fine)
    relevance     = round(random.betavariate(8, 2), 4)   # skewed high

    started_at = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    ended_at   = started_at + timedelta(milliseconds=latency_ms)

    status = "ok"
    if hallucination > 0.7:
        status = "error"
    elif latency_ms > 3500:
        status = "ok"   # slow but not an error

    return {
        "span_id":            str(uuid.uuid4()),
        "trace_id":           str(uuid.uuid4()),
        "project_id":         project_id,
        "name":               "llm_call",
        "kind":               "llm",
        "status":             status,
        "model":              model,
        "provider":           provider,
        "prompt":             random.choice(SAMPLE_PROMPTS),
        "response":           random.choice(SAMPLE_RESPONSES),
        "latency_ms":         latency_ms,
        "input_tokens":       input_tokens,
        "output_tokens":      output_tokens,
        "total_tokens":       total_tokens,
        "cost_usd":           cost_usd,
        "hallucination_score": hallucination,
        "relevance_score":    relevance,
        "metadata":           json.dumps({"seeded": True}),
        "started_at":         started_at,
        "ended_at":           ended_at,
    }


async def seed():
    import asyncpg

    print("Connecting to database...")
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=3)

    async with pool.acquire() as conn:

        # ── Seed projects ─────────────────────────────────────
        print("Seeding projects...")
        for slug, description in PROJECTS:
            await conn.execute(
                """
                INSERT INTO projects (id, org_id, name, slug, key, description)
                VALUES ($1, '00000000-0000-0000-0000-000000000001', $2, $3, $3, $4)
                ON CONFLICT DO NOTHING
                """,
                str(uuid.uuid4()), slug.replace("-", " ").title(), slug, description,
            )

        # Spans store the project's *key* (not its UUID) in project_id; the key is what the dashboard,
        # the API and the row-level-security policies match on. Seeded projects use key = slug.
        rows = await conn.fetch(
            "SELECT slug, key FROM projects WHERE key = ANY($1::text[])", [slug for slug, _ in PROJECTS]
        )
        project_map = {r["slug"]: r["key"] for r in rows}
        if len(project_map) != len(PROJECTS):
            print("ERROR: Some seed projects were not found after inserting them. Did the migrations run (make db-init)?")
            return

        # ── Seed spans ────────────────────────────────────────
        print("Seeding 300 sample spans...")
        INSERT_SPAN = """
            INSERT INTO spans (
                span_id, trace_id, project_id, name, kind, status,
                model, provider, prompt, response,
                latency_ms, input_tokens, output_tokens, total_tokens,
                cost_usd, hallucination_score, relevance_score,
                metadata, started_at, ended_at, scored_at
            ) VALUES (
                $1, $2, $3, $4, $5, $6,
                $7, $8, $9, $10,
                $11, $12, $13, $14,
                $15, $16, $17,
                $18::jsonb, $19, $20, $19
            )
            ON CONFLICT (span_id) DO NOTHING
        """
        spans_inserted = 0
        for slug, project_id in project_map.items():   # project_id here is the project key
            for i in range(100):   # 100 spans per project
                hours_ago = random.uniform(0.1, 23.9)
                s = random_span(project_id, hours_ago)
                await conn.execute(
                    INSERT_SPAN,
                    s["span_id"], s["trace_id"], s["project_id"],
                    s["name"], s["kind"], s["status"],
                    s["model"], s["provider"], s["prompt"], s["response"],
                    s["latency_ms"], s["input_tokens"], s["output_tokens"], s["total_tokens"],
                    s["cost_usd"], s["hallucination_score"], s["relevance_score"],
                    s["metadata"], s["started_at"], s["ended_at"],
                )
                spans_inserted += 1

        print(f"  Inserted {spans_inserted} spans")

    await pool.close()
    print()
    print("Seed complete.")
    print("  → make db-shell → SELECT count(*), project_id FROM spans GROUP BY project_id;")
    print("  → make backfill   (builds the hourly rollups the dashboard charts read; `make seed` does this for you)")


if __name__ == "__main__":
    asyncio.run(seed())
