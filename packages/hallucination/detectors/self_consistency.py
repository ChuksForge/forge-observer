"""
packages/hallucination/detectors/self_consistency.py

Self-consistency hallucination detector.

Theory:
  If an LLM is confident in a claim, it will state it consistently across
  multiple independent runs. If responses vary wildly on factual claims,
  that variance is a signal of hallucination risk — the model is guessing.

Implementation:
  1. Re-run the SAME prompt N times (default: 3) at temperature > 0
  2. Embed all responses using a lightweight embedding
  3. Compute pairwise cosine similarities
  4. Low average similarity → high variance → high hallucination score

Score mapping:
  avg_cosine_sim → hallucination_score
  0.95+          → 0.05  (near-identical: very consistent)
  0.85–0.95      → 0.20  (high consistency: minor wording variation)
  0.70–0.85      → 0.45  (moderate consistency: some content variation)
  0.50–0.70      → 0.65  (low consistency: significant disagreement)
  < 0.50         → 0.85  (very inconsistent: strong hallucination signal)

Cost:
  N API calls × span cost. Default N=3 → 3× input token cost.
  Gate behind `FORGE_SELF_CONSISTENCY_ENABLED=true` — off by default.

Limitations:
  - Does not work well for creative/open-ended tasks (high variance expected)
  - Expensive for long prompts
  - Not applicable for non-deterministic tasks
  Mitigated: skip if prompt appears creative (detected via system prompt keywords)
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from typing import Optional

from ..scoring import DetectorResult

logger = logging.getLogger("forge.hallucination.self_consistency")

# Feature flag — off by default (expensive)
ENABLED = os.getenv("FORGE_SELF_CONSISTENCY_ENABLED", "false").lower() == "true"
N_RUNS  = int(os.getenv("FORGE_SELF_CONSISTENCY_RUNS", "3"))

# Keywords that indicate creative/subjective tasks — skip self-consistency
CREATIVE_KEYWORDS = {
    "write a", "create a", "generate a", "draft a", "compose a",
    "tell me a story", "write me a poem", "brainstorm", "suggest ideas",
    "be creative", "roleplay", "imagine",
}


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """Cosine similarity between two vectors."""
    dot   = sum(x * y for x, y in zip(a, b))
    mag_a = math.sqrt(sum(x * x for x in a))
    mag_b = math.sqrt(sum(x * x for x in b))
    if mag_a == 0 or mag_b == 0:
        return 0.0
    return dot / (mag_a * mag_b)


def _variance_to_score(avg_similarity: float) -> float:
    """Map average cosine similarity to hallucination score."""
    if avg_similarity >= 0.95:
        return 0.05
    elif avg_similarity >= 0.85:
        return 0.20
    elif avg_similarity >= 0.70:
        return 0.45
    elif avg_similarity >= 0.50:
        return 0.65
    else:
        return 0.85


def _is_creative_task(prompt: str, system_prompt: str = "") -> bool:
    """Return True if the task appears creative/subjective — skip self-consistency."""
    text = (prompt + " " + system_prompt).lower()
    return any(kw in text for kw in CREATIVE_KEYWORDS)


class SelfConsistencyDetector:
    """
    Hallucination detector via multi-run response variance.

    Args:
        api_key:      Anthropic API key
        model:        Model to re-run (should match the original span's model)
        n_runs:       Number of independent runs (default: 3)
        temperature:  Sampling temperature for re-runs (default: 0.7)
        max_tokens:   Max output tokens per run
    """

    def __init__(
        self,
        api_key:     Optional[str] = None,
        model:       str = "claude-haiku-4-5-20251001",
        n_runs:      int = N_RUNS,
        temperature: float = 0.7,
        max_tokens:  int = 512,
    ):
        self.api_key     = api_key or os.getenv("ANTHROPIC_API_KEY", "")
        self.model       = model
        self.n_runs      = n_runs
        self.temperature = temperature
        self.max_tokens  = max_tokens

    async def run(
        self,
        span_id:       str,
        prompt:        str,
        response:      str,
        system_prompt: Optional[str] = None,
    ) -> DetectorResult:
        """
        Run self-consistency check. Returns DetectorResult.
        Skipped if: disabled, creative task, or missing API key.
        """
        t_start = time.perf_counter()

        if not ENABLED:
            return DetectorResult(
                detector="self_consistency",
                skipped=True,
                skip_reason="FORGE_SELF_CONSISTENCY_ENABLED not set",
            )

        if not self.api_key:
            return DetectorResult(
                detector="self_consistency",
                skipped=True,
                skip_reason="No ANTHROPIC_API_KEY configured",
            )

        if _is_creative_task(prompt, system_prompt or ""):
            return DetectorResult(
                detector="self_consistency",
                skipped=True,
                skip_reason="Creative/subjective task — self-consistency not applicable",
            )

        if not prompt or not prompt.strip():
            return DetectorResult(
                detector="self_consistency",
                skipped=True,
                skip_reason="Empty prompt",
            )

        try:
            # Run N independent completions concurrently
            runs = await asyncio.gather(
                *[self._single_run(prompt, system_prompt) for _ in range(self.n_runs)],
                return_exceptions=True,
            )

            # Filter out exceptions
            responses = [r for r in runs if isinstance(r, str) and r.strip()]
            if len(responses) < 2:
                latency = int((time.perf_counter() - t_start) * 1000)
                return DetectorResult(
                    detector="self_consistency",
                    skipped=True,
                    skip_reason=f"Too few successful runs ({len(responses)}/{self.n_runs})",
                    latency_ms=latency,
                )

            # Embed all responses
            embeddings = await asyncio.gather(
                *[self._embed(r) for r in responses],
                return_exceptions=True,
            )
            embeddings = [e for e in embeddings if isinstance(e, list)]

            if len(embeddings) < 2:
                latency = int((time.perf_counter() - t_start) * 1000)
                return DetectorResult(
                    detector="self_consistency",
                    skipped=True,
                    skip_reason="Embedding failed",
                    latency_ms=latency,
                )

            # Pairwise cosine similarities
            sims = []
            for i in range(len(embeddings)):
                for j in range(i + 1, len(embeddings)):
                    sims.append(_cosine_similarity(embeddings[i], embeddings[j]))

            avg_sim = sum(sims) / len(sims)
            score   = _variance_to_score(avg_sim)
            latency = int((time.perf_counter() - t_start) * 1000)

            reasoning = (
                f"Ran {len(responses)} independent completions. "
                f"Average cosine similarity: {avg_sim:.3f}. "
                f"{'High variance suggests hallucination risk.' if score > 0.4 else 'Responses are consistent.'}"
            )

            return DetectorResult(
                detector="self_consistency",
                score=score,
                reasoning=reasoning,
                confidence=0.7,   # Self-consistency is a proxy signal, not ground truth
                latency_ms=latency,
            )

        except Exception as e:
            latency = int((time.perf_counter() - t_start) * 1000)
            logger.error("Self-consistency error for span %s: %s", span_id, e)
            return DetectorResult(
                detector="self_consistency",
                skipped=True,
                skip_reason=f"Error: {type(e).__name__}: {e}",
                latency_ms=latency,
            )

    async def _single_run(
        self,
        prompt:        str,
        system_prompt: Optional[str],
    ) -> str:
        """Run a single completion and return the response text."""
        import httpx

        messages = []
        if isinstance(prompt, str):
            # Try to parse as JSON messages array, else treat as plain text
            try:
                import json as _json
                parsed = _json.loads(prompt)
                if isinstance(parsed, list):
                    messages = parsed
                else:
                    messages = [{"role": "user", "content": prompt}]
            except Exception:
                messages = [{"role": "user", "content": prompt}]
        else:
            messages = [{"role": "user", "content": str(prompt)}]

        body: dict = {
            "model":       self.model,
            "max_tokens":  self.max_tokens,
            "temperature": self.temperature,
            "messages":    messages,
        }
        if system_prompt:
            body["system"] = system_prompt

        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key":         self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type":      "application/json",
                },
                json=body,
            )
            resp.raise_for_status()
            data = resp.json()
            return data["content"][0]["text"]

    async def _embed(self, text: str) -> list[float]:
        """
        Embed text using a character n-gram TF-IDF approximation.

        We deliberately avoid calling an embedding API here to keep
        self-consistency cost bounded at N LLM calls (not N+N embed calls).
        Character trigrams give sufficient signal for response-level similarity.

        Production upgrade path: swap this for text-embedding-3-small
        when you have budget for N+1 API calls per span.
        """
        # Character trigram frequency vector
        text = text.lower()[:2000]   # cap at 2000 chars
        trigrams: dict[str, int] = {}
        for i in range(len(text) - 2):
            tg = text[i:i+3]
            trigrams[tg] = trigrams.get(tg, 0) + 1

        if not trigrams:
            return [0.0] * 100

        # Project to fixed 256-dim space via hash bucketing
        dim = 256
        vec = [0.0] * dim
        for tg, count in trigrams.items():
            idx = hash(tg) % dim
            vec[idx] += count

        # L2 normalize
        mag = math.sqrt(sum(x * x for x in vec))
        if mag > 0:
            vec = [x / mag for x in vec]

        return vec
