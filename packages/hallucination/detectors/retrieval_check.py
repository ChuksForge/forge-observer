"""
packages/hallucination/detectors/retrieval_check.py

RAG Retrieval-Check hallucination detector.

Theory:
  In a RAG pipeline, the model should base its response on retrieved context.
  Claims in the response that have no grounding in the retrieved chunks are
  likely hallucinations — the model "went off script".

  This detector compares response sentences against retrieved context to find
  claims that are NOT supported by any chunk. The proportion of unsupported
  claims maps to a hallucination score.

How users activate it:
  Pass retrieved context in span metadata:
    with forge.start_span("rag_step") as span:
        span.metadata["retrieved_chunks"] = ["chunk 1 text", "chunk 2 text"]

  The detector reads span.metadata["retrieved_chunks"] automatically.
  Without this key, the detector is skipped.

Implementation approach:
  We use a simple overlap-based faithfulness check (similar to RAGAS faithfulness):
  1. Split response into sentences
  2. For each sentence, compute lexical overlap with any retrieved chunk
  3. Sentences with overlap < threshold are "unsupported"
  4. hallucination_score = unsupported_count / total_sentences

  This avoids an LLM call for the check itself (the judge already did that).
  For now this is the appropriate trade-off. It could later be upgraded
  to an LLM-based faithfulness scorer for higher accuracy on complex claims.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Optional

from ..scoring import DetectorResult

logger = logging.getLogger("forge.hallucination.retrieval_check")

# Minimum word overlap ratio to consider a sentence "supported" by a chunk
SUPPORT_THRESHOLD = float(__import__("os").getenv("FORGE_RETRIEVAL_THRESHOLD", "0.25"))


def _tokenize(text: str) -> set[str]:
    """Simple word tokenizer — lowercase, strip punctuation, remove stopwords."""
    STOPWORDS = {
        "the", "a", "an", "and", "or", "but", "in", "on", "at", "to",
        "for", "of", "with", "by", "from", "is", "are", "was", "were",
        "be", "been", "being", "have", "has", "had", "do", "does", "did",
        "will", "would", "could", "should", "may", "might", "this", "that",
        "it", "its", "i", "you", "he", "she", "we", "they", "my", "your",
    }
    words = re.findall(r'\b[a-z]+\b', text.lower())
    return {w for w in words if w not in STOPWORDS and len(w) > 2}


def _sentence_overlap(sentence_tokens: set[str], chunk_tokens: set[str]) -> float:
    """
    Jaccard-like overlap: how much of the sentence is covered by the chunk.
    Returns 0.0–1.0. Denominator is sentence length (not union).
    """
    if not sentence_tokens:
        return 0.0
    intersection = sentence_tokens & chunk_tokens
    return len(intersection) / len(sentence_tokens)


def _split_sentences(text: str) -> list[str]:
    """Split response into sentences for per-claim analysis."""
    # Simple sentence splitter — handles common endings
    sentences = re.split(r'(?<=[.!?])\s+', text.strip())
    # Filter very short fragments (< 5 words) — likely not factual claims
    return [s.strip() for s in sentences if len(s.split()) >= 5]


def check_faithfulness(
    response: str,
    retrieved_chunks: list[str],
    threshold: float = SUPPORT_THRESHOLD,
) -> tuple[float, list[str], str]:
    """
    Core faithfulness check — pure function, no I/O, fully testable.

    Returns:
        (score, unsupported_sentences, reasoning)
        score: 0.0 = fully grounded, 1.0 = nothing supported
    """
    sentences = _split_sentences(response)
    if not sentences:
        return 0.0, [], "Response has no substantive sentences to check"

    # Pre-tokenize all chunks once
    chunk_token_sets = [_tokenize(c) for c in retrieved_chunks if c.strip()]
    if not chunk_token_sets:
        return 0.0, [], "No retrieved chunks to check against"

    unsupported: list[str] = []

    for sentence in sentences:
        s_tokens = _tokenize(sentence)
        if not s_tokens:
            continue

        # Is this sentence supported by ANY chunk?
        max_overlap = max(
            _sentence_overlap(s_tokens, chunk_tokens)
            for chunk_tokens in chunk_token_sets
        )

        if max_overlap < threshold:
            unsupported.append(sentence)

    score = len(unsupported) / len(sentences)
    reasoning = (
        f"Checked {len(sentences)} sentences against {len(retrieved_chunks)} chunks. "
        f"{len(unsupported)} unsupported (threshold={threshold:.0%}). "
        f"Faithfulness score: {1 - score:.0%}."
    )

    return score, unsupported, reasoning


class RetrievalCheckDetector:
    """
    Checks that response claims are grounded in retrieved context.

    Activated only when span metadata contains "retrieved_chunks".
    Skipped automatically for non-RAG spans.
    """

    async def run(
        self,
        span_id:         str,
        prompt:          str,
        response:        str,
        system_prompt:   Optional[str] = None,
        metadata:        Optional[dict] = None,
    ) -> DetectorResult:
        """
        Run retrieval faithfulness check. Returns DetectorResult.
        Skipped if span has no retrieved_chunks in metadata.
        """
        t_start = time.perf_counter()
        meta    = metadata or {}

        # Retrieve chunks from span metadata
        chunks = meta.get("retrieved_chunks") or meta.get("context_chunks")

        if not chunks:
            return DetectorResult(
                detector="retrieval_check",
                skipped=True,
                skip_reason="No retrieved_chunks in span metadata — not a RAG span",
            )

        if not isinstance(chunks, list):
            chunks = [str(chunks)]

        if not response or not response.strip():
            return DetectorResult(
                detector="retrieval_check",
                skipped=True,
                skip_reason="Empty response",
            )

        try:
            score, unsupported, reasoning = check_faithfulness(response, chunks)
            latency = int((time.perf_counter() - t_start) * 1000)

            return DetectorResult(
                detector="retrieval_check",
                score=score,
                reasoning=reasoning,
                flagged_claims=unsupported[:5],   # top 5 unsupported claims
                confidence=0.65,   # moderate confidence — lexical overlap is an approximation
                latency_ms=latency,
            )

        except Exception as e:
            latency = int((time.perf_counter() - t_start) * 1000)
            logger.error("Retrieval check error for span %s: %s", span_id, e)
            return DetectorResult(
                detector="retrieval_check",
                skipped=True,
                skip_reason=f"Error: {type(e).__name__}: {e}",
                latency_ms=latency,
            )
