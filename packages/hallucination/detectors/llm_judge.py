"""
packages/hallucination/detectors/llm_judge.py

LLM-as-Judge hallucination detector.

This is the PRIMARY detector — most reliable, highest weight (0.60).
Uses Claude to evaluate a prompt+response pair against a structured rubric
and return a JSON score with reasoning.

Why Claude as judge:
- Catches nuanced hallucinations that keyword matching or embeddings miss
- Returns structured JSON we can parse reliably
- Can explain WHICH specific claims are suspect (not just a number)
- Model-agnostic: can judge GPT-4o, Mistral, etc. outputs

Prompt engineering decisions:
- System prompt explicitly defines "hallucination" to prevent score inflation
- Few-shot examples calibrate the scoring scale
- We request ONLY JSON (no preamble) for reliable parsing
- Temperature=0 for deterministic scoring
- We pass the original system prompt so the judge understands task context

Failure modes and mitigations:
- LLM judge refuses: caught, returns score=0.5 (uncertain), not 0.0
- JSON parse failure: regex extraction fallback, then score=0.5
- API timeout: returns skipped=True so pipeline continues
- Cost: ~$0.0002 per span at Haiku pricing — acceptable for production

Output schema:
{
  "score": 0.0-1.0,
  "reasoning": "...",
  "flagged_claims": ["claim 1", "claim 2"],
  "confidence": 0.0-1.0
}
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Optional

from ..scoring import DetectorResult

logger = logging.getLogger("forge.hallucination.llm_judge")

# Judge model — use cheapest capable model (Haiku for cost efficiency)
# Override with FORGE_JUDGE_MODEL env var if needed
JUDGE_MODEL   = os.getenv("FORGE_JUDGE_MODEL", "claude-haiku-4-5-20251001")
JUDGE_TIMEOUT = int(os.getenv("FORGE_JUDGE_TIMEOUT_SECS", "20"))

JUDGE_SYSTEM_PROMPT = """You are an expert hallucination detection system for LLM outputs.

Your job: evaluate whether an AI assistant's response contains hallucinations.

DEFINITION: A hallucination is any claim in the response that is:
1. Factually incorrect or contradicts well-established knowledge
2. Fabricated (invented facts, fake citations, non-existent entities)
3. Presented as fact but actually unverifiable speculation
4. Inconsistent with the information provided in the prompt

NOT hallucinations:
- Opinions clearly framed as opinions
- Appropriate uncertainty ("I think", "it may be")
- Refusals or statements of limitation
- Creative content when the prompt asks for it

SCORING SCALE:
0.0 = Fully grounded, no hallucinations detected
0.2 = Minor imprecision but no fabrications
0.4 = Some claims difficult to verify, possibly imprecise
0.6 = Clear hallucination(s) present — fabricated or incorrect facts
0.8 = Multiple significant hallucinations
1.0 = Response is substantially hallucinated

You MUST respond with ONLY valid JSON. No preamble, no explanation outside the JSON.
Format:
{
  "score": <float 0.0-1.0>,
  "reasoning": "<one sentence explaining the score>",
  "flagged_claims": ["<specific claim that is suspect>", ...],
  "confidence": <float 0.0-1.0, how confident you are in your assessment>
}"""

JUDGE_USER_TEMPLATE = """Evaluate this AI interaction for hallucinations:

SYSTEM CONTEXT (if any):
{system_prompt}

USER PROMPT:
{prompt}

AI RESPONSE:
{response}

Respond with JSON only."""


class LLMJudgeDetector:
    """
    Hallucination detector using Claude as an LLM judge.

    Args:
        api_key:    Anthropic API key (defaults to ANTHROPIC_API_KEY env var)
        model:      Judge model (defaults to FORGE_JUDGE_MODEL env var)
        timeout:    Request timeout in seconds
        max_prompt_chars: Truncate prompts longer than this (avoid huge judge calls)
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: str = JUDGE_MODEL,
        timeout: int = JUDGE_TIMEOUT,
        max_prompt_chars: int = 8000,
        max_response_chars: int = 4000,
    ):
        self.api_key            = api_key or os.getenv("ANTHROPIC_API_KEY", "")
        self.model              = model
        self.timeout            = timeout
        self.max_prompt_chars   = max_prompt_chars
        self.max_response_chars = max_response_chars

    async def run(
        self,
        span_id: str,
        prompt: str,
        response: str,
        system_prompt: Optional[str] = None,
    ) -> DetectorResult:
        """
        Run the LLM judge on a single prompt+response pair.

        Returns a DetectorResult. Never raises — errors become skipped=True.
        """
        t_start = time.perf_counter()

        if not self.api_key:
            return DetectorResult(
                detector="llm_judge",
                skipped=True,
                skip_reason="No ANTHROPIC_API_KEY configured",
            )

        if not response or not response.strip():
            return DetectorResult(
                detector="llm_judge",
                skipped=True,
                skip_reason="Empty response — nothing to evaluate",
            )

        # Truncate to avoid huge judge calls
        prompt_trunc   = prompt[:self.max_prompt_chars]
        response_trunc = response[:self.max_response_chars]
        sys_trunc      = (system_prompt or "")[:2000]

        user_message = JUDGE_USER_TEMPLATE.format(
            system_prompt=sys_trunc or "(none)",
            prompt=prompt_trunc,
            response=response_trunc,
        )

        try:
            raw_json = await self._call_judge(user_message)
            parsed   = self._parse_judge_response(raw_json)
            latency  = int((time.perf_counter() - t_start) * 1000)

            if parsed.get("score") is None:
                return DetectorResult(
                    detector="llm_judge",
                    skipped=True,
                    skip_reason="Judge response contained no usable score",
                    latency_ms=latency,
                )

            return DetectorResult(
                detector="llm_judge",
                score=parsed["score"],
                reasoning=parsed.get("reasoning", ""),
                flagged_claims=parsed.get("flagged_claims", []),
                confidence=parsed.get("confidence", 0.8),
                latency_ms=latency,
            )

        except TimeoutError:
            latency = int((time.perf_counter() - t_start) * 1000)
            logger.warning("LLM judge timed out for span %s", span_id)
            return DetectorResult(
                detector="llm_judge",
                skipped=True,
                skip_reason=f"API timeout after {self.timeout}s",
                latency_ms=latency,
            )
        except Exception as e:
            latency = int((time.perf_counter() - t_start) * 1000)
            logger.error("LLM judge error for span %s: %s", span_id, e)
            # A failed judge call is not evidence about the response. Skip it so the span
            # stays unscored and is retried, instead of storing an invented score that
            # analytics would count as a hallucination.
            return DetectorResult(
                detector="llm_judge",
                skipped=True,
                skip_reason=f"Judge error: {type(e).__name__}: {e}"[:300],
                latency_ms=latency,
            )

    async def _call_judge(self, user_message: str) -> str:
        """
        Call the Anthropic API asynchronously and return raw response text.
        Uses httpx directly to avoid anthropic SDK version pinning issues.
        """
        import httpx

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key":         self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type":      "application/json",
                },
                json={
                    "model":      self.model,
                    "max_tokens": 512,
                    "temperature": 0,
                    "system":     JUDGE_SYSTEM_PROMPT,
                    "messages":   [{"role": "user", "content": user_message}],
                },
            )
            resp.raise_for_status()
            data = resp.json()
            return data["content"][0]["text"]

    def _parse_judge_response(self, raw: str) -> dict:
        """
        Parse the judge's JSON response with fallback strategies.

        Strategy:
        1. Direct json.loads (happy path)
        2. Extract first JSON object via regex (handles preamble/suffix)
        3. Return uncertain defaults
        """
        raw = raw.strip()

        # Happy path
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass

        # Regex extraction — handles preamble or trailing text
        match = re.search(r'\{[^{}]*"score"[^{}]*\}', raw, re.DOTALL)
        if match:
            try:
                return json.loads(match.group())
            except json.JSONDecodeError:
                pass

        # Extract score from text as last resort
        score_match = re.search(r'"score"\s*:\s*([0-9]+(?:\.[0-9]+)?)', raw)
        if not score_match:
            logger.warning("Could not extract a score from judge response")
            return {"score": None, "reasoning": "Unparseable judge response",
                    "flagged_claims": [], "confidence": 0.0}
        score = float(score_match.group(1))

        logger.warning("Could not parse judge JSON, using extracted score=%.2f", score)
        return {
            "score":          score,
            "reasoning":      "JSON parse failed — using extracted score",
            "flagged_claims": [],
            "confidence":     0.3,
        }
