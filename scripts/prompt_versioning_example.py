"""
scripts/prompt_versioning_example.py

Prompt versioning demo: register two prompt versions through the SDK, run traces with both, then print
the diff and the metric comparison from the API. No LLM key needed: the "model" is simulated
(v2 is deliberately less error-prone and a little slower).

Needs the stack running (`make up`, `make db-init`). Hallucination scores appear once the
hallucination scorer has processed the traces, so the comparison starts with latency, errors and
cost and picks up hallucination rate as scoring completes.

    python scripts/prompt_versioning_example.py
"""

from __future__ import annotations

import asyncio
import os
import random
import sys
import time

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../packages/sdk/python"))

import forge_sdk as forge  # noqa: E402

API = os.getenv("FORGE_API_URL", "http://localhost:8000")
PROJECT = os.getenv("FORGE_PROJECT", "prompt-demo")

V1 = """You are a support assistant for Acme.
- Always cite the policy document.
- Keep answers under 100 words.
Answer in {{language}}."""

V2 = """You are a support assistant for Acme.
- Always cite the policy document and quote the relevant clause.
- Keep answers under 100 words.
- If the policy does not cover the question, say so instead of guessing.
Answer in {{language}}."""


async def main() -> None:
    forge.init(api_key=os.getenv("FORGE_API_KEY", "fobs_dev_local"), project=PROJECT,
               ingest_url=os.getenv("FORGE_INGEST_URL", "http://localhost:8001"),
               api_url=API, auto_patch=False)

    v1 = forge.prompt("support-bot", V1, description="baseline")
    v2 = forge.prompt("support-bot", V2, description="adds clause quoting and a refusal rule")
    print(f"v1 id: {v1.id}\nv2 id: {v2.id}")

    def fake_llm(pv, question: str) -> str:
        time.sleep(random.uniform(0.01, 0.03 if pv is v1 else 0.05))
        if random.random() < (0.06 if pv is v1 else 0.02):
            raise RuntimeError("simulated provider error")
        return f"[{pv.name}] answer to: {question}"

    for pv in (v1, v2):
        @forge.trace(name="support_answer", prompt_version=pv, model="demo-model", provider="demo")
        def answer(question: str, _pv=pv) -> str:
            return fake_llm(_pv, question)

        for i in range(60):
            try:
                answer(f"question {i}")
            except RuntimeError:
                pass

    await forge.flush()
    await asyncio.sleep(3)          # let the worker write spans

    async with httpx.AsyncClient(base_url=f"{API}/api/v1", timeout=15) as http:
        versions = (await http.get("/prompts/support-bot/versions", params={"project_id": PROJECT})).json()
        print("\nversions:", [(v["version"], v["parent_version"], v["trace_count"]) for v in versions["versions"]])

        diff = (await http.get("/prompts/support-bot/diff",
                               params={"project_id": PROJECT, "from": "v1", "to": "v2"})).json()
        print(f"\ndiff: {diff['change_kind']} (similarity {diff['similarity']})")
        for c in diff["changes"]:
            print(f"  {c['type']:<9} {c['new'] or c['old']}")

        cmp_ = (await http.get("/prompts/support-bot/compare",
                               params={"project_id": PROJECT, "base": "v1", "candidate": "v2"})).json()
        print(f"\ncompare: {cmp_['overall']}")
        for line in cmp_["summary"]:
            print(" ", line)


if __name__ == "__main__":
    asyncio.run(main())
