"""
packages/hallucination/scoring.py

Core data structures for hallucination scoring.

Design decisions:
- HallucinationScore is the single output type from every detector.
  The pipeline aggregates across detectors using a weighted average.
- Severity buckets map score ranges to human-readable labels used in the
  dashboard badge system (LOW / MEDIUM / HIGH / CRITICAL).
- We store score, reasoning, and flagged_claims separately so the dashboard
  can show WHY a span was flagged, not just a number.
- detector_scores preserves per-detector breakdown for debugging.

Score semantics (0.0 → 1.0):
  0.00 – 0.29  LOW       Model response appears grounded and accurate
  0.30 – 0.59  MEDIUM    Some claims may be unverifiable or imprecise
  0.60 – 0.79  HIGH      Likely hallucination detected — review required
  0.80 – 1.00  CRITICAL  Strong hallucination signal — flag for human review
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class Severity(str, Enum):
    LOW      = "low"
    MEDIUM   = "medium"
    HIGH     = "high"
    CRITICAL = "critical"


@dataclass
class DetectorResult:
    """
    Output from a single detector run.

    Attributes:
        detector:       Name of the detector (e.g. "llm_judge")
        score:          Hallucination probability 0.0–1.0 (higher = more likely)
        reasoning:      Human-readable explanation of the score
        flagged_claims: Specific claims in the response the detector found suspect
        confidence:     How confident the detector is in its own score (0.0–1.0)
                        Used for weighted aggregation: low-confidence detectors
                        contribute less to the final score.
        latency_ms:     Wall-clock time the detector took
        skipped:        True if the detector was not applicable (e.g. no RAG context)
        skip_reason:    Why the detector was skipped
    """
    detector:       str
    score:          float = 0.0
    reasoning:      str   = ""
    flagged_claims: list[str] = field(default_factory=list)
    confidence:     float = 1.0
    latency_ms:     int   = 0
    skipped:        bool  = False
    skip_reason:    str   = ""

    def __post_init__(self):
        self.score      = max(0.0, min(1.0, self.score))
        self.confidence = max(0.0, min(1.0, self.confidence))


@dataclass
class HallucinationScore:
    """
    Aggregated hallucination assessment for a single span.

    This is what gets written to spans.hallucination_score (and the full
    JSON breakdown to a scoring_jobs row for the detail panel).

    Attributes:
        span_id:          The span being scored
        score:            Weighted aggregate across all detectors (0.0–1.0)
        severity:         Human-readable severity bucket
        reasoning:        Combined reasoning from all active detectors
        flagged_claims:   Union of all flagged claims across detectors
        detector_scores:  Per-detector breakdown for debugging
        detectors_run:    How many detectors ran (vs skipped)
        total_latency_ms: Combined wall-clock time across all detectors
        error:            If scoring failed entirely, the error message
    """
    span_id:          str
    score:            float = 0.0
    severity:         Severity = Severity.LOW
    reasoning:        str = ""
    flagged_claims:   list[str] = field(default_factory=list)
    detector_scores:  dict[str, float] = field(default_factory=dict)
    detector_details: dict[str, DetectorResult] = field(default_factory=dict)
    detectors_run:    int = 0
    total_latency_ms: int = 0
    error:            Optional[str] = None

    def __post_init__(self):
        self.score    = max(0.0, min(1.0, self.score))
        self.severity = classify_severity(self.score)

    def to_dict(self) -> dict:
        return {
            "span_id":         self.span_id,
            "score":           round(self.score, 4),
            "severity":        self.severity.value,
            "reasoning":       self.reasoning,
            "flagged_claims":  self.flagged_claims,
            "detector_scores": self.detector_scores,
            "detectors_run":   self.detectors_run,
            "total_latency_ms": self.total_latency_ms,
            "error":           self.error,
        }


def classify_severity(score: float) -> Severity:
    """Map a 0.0–1.0 score to a Severity bucket."""
    if score < 0.30:
        return Severity.LOW
    elif score < 0.60:
        return Severity.MEDIUM
    elif score < 0.80:
        return Severity.HIGH
    else:
        return Severity.CRITICAL


def aggregate_detector_results(
    span_id: str,
    results: list[DetectorResult],
    weights: Optional[dict[str, float]] = None,
) -> HallucinationScore:
    """
    Aggregate multiple DetectorResult objects into a single HallucinationScore.

    Aggregation strategy:
    - Weighted average of scores, using detector confidence × configured weight
    - Skipped detectors are excluded from the average entirely
    - If zero detectors ran (all skipped), score is 0.0 with a note
    - flagged_claims is the union across all detectors (deduplicated)

    Default weights (can be overridden via config):
        llm_judge:          0.60  (most reliable, but costly)
        self_consistency:   0.25  (reliable for factual tasks)
        retrieval_check:    0.15  (only applies to RAG)

    Args:
        span_id:  The span being scored
        results:  List of DetectorResult from each detector
        weights:  Optional override dict {detector_name: weight}
    """
    default_weights: dict[str, float] = {
        "llm_judge":        0.60,
        "self_consistency": 0.25,
        "retrieval_check":  0.15,
    }
    w = weights or default_weights

    active = [r for r in results if not r.skipped]

    if not active:
        skipped_reasons = "; ".join(
            f"{r.detector}: {r.skip_reason}" for r in results if r.skipped
        )
        return HallucinationScore(
            span_id=span_id,
            score=0.0,
            reasoning=f"No detectors ran. {skipped_reasons}",
            detectors_run=0,
            total_latency_ms=sum(r.latency_ms for r in results),
        )

    # Weighted average: each detector contributes weight × confidence × score
    total_weight = 0.0
    weighted_sum = 0.0
    all_reasoning: list[str] = []
    all_claims:    list[str] = []
    per_detector:  dict[str, float] = {}

    for r in active:
        det_weight = w.get(r.detector, 0.10)   # unknown detectors get 10%
        effective_weight = det_weight * r.confidence
        weighted_sum  += effective_weight * r.score
        total_weight  += effective_weight
        per_detector[r.detector] = round(r.score, 4)

        if r.reasoning:
            all_reasoning.append(f"[{r.detector}] {r.reasoning}")
        all_claims.extend(r.flagged_claims)

    final_score = weighted_sum / total_weight if total_weight > 0 else 0.0

    return HallucinationScore(
        span_id=span_id,
        score=final_score,
        reasoning=" | ".join(all_reasoning),
        flagged_claims=list(dict.fromkeys(all_claims)),  # deduplicate, preserve order
        detector_scores=per_detector,
        detectors_run=len(active),
        total_latency_ms=sum(r.latency_ms for r in results),
    )
