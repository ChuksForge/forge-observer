# Statistical methodology: comparing prompt versions

This page documents exactly what ForgeObserver computes when you compare two prompt versions (the **Compare** tab, `GET /prompts/{name}/compare`), what each number does and does not tell you, and where the method is limited. The implementation is a single pure function, `compare_versions` in [`packages/versioning/compare.py`](../packages/versioning/compare.py), covered by [`tests/versioning/test_compare.py`](../tests/versioning/test_compare.py).

The short version: rates get a two-proportion z-test, mean latency and mean cost get a Welch-style normal approximation, and percentiles and token counts get a delta with no test. Every p-value is two-sided at a fixed alpha of 0.05, with no multiple-comparison correction and no confidence intervals. The data is observational, so a significant result is evidence of a difference between the two sets of traces. It does not prove the prompt caused the difference.

## 1. What is being compared

For each version, the API runs one aggregate query (`version_stats` in `apps/api/services/prompt_service.py`) over spans where:

- `kind = 'llm'`
- `prompt_version` is the version being compared
- `started_at` falls inside the selected window (all time when no window is chosen)

| Quantity | Definition |
|----------|------------|
| `n` (traces) | Count of matching LLM spans |
| `errors` | Spans whose `status` is anything other than `ok` |
| `scored` | Spans that have a hallucination score |
| `hallucinated` | Scored spans with `hallucination_score >= 0.5` |
| Latency, cost, tokens | Averages over all matching spans, error spans included |
| Latency SD, cost SD | Sample standard deviation (`STDDEV_SAMP`) |
| p50 and p95 latency | `percentile_cont` over all matching spans |

Two details matter when you try to reproduce a number by hand:

- **The hallucination rate uses scored spans as its denominator, not all traces.** A version with 279 traces of which 250 were scored has a hallucination rate computed over 250. That is why 9.9% can appear next to "279 traces" even though no whole count out of 279 rounds to 9.9%.
- **Error spans count toward latency and cost.** A fast failure pulls the mean latency down, and a version that errors more often can look faster for that reason.

## 2. Which test is used for which metric

All tracked metrics are "lower is better". `delta` is always `candidate - base`.

| Metric | Rate or mean | Denominator for the sample-size check | Test | p-value shown |
|--------|--------------|----------------------------------------|------|---------------|
| Hallucination rate | Rate | `scored` | Two-proportion z-test | Yes |
| Error rate | Rate | `n` | Two-proportion z-test | Yes |
| Average latency | Mean | `n` | Welch-style normal approximation | Yes |
| Average cost per call | Mean | `n` | Welch-style normal approximation | Yes |
| p50 latency | Percentile | `n` | None | No ("delta only") |
| p95 latency | Percentile | `n` | None | No ("delta only") |
| Average tokens | Mean | `n` | None | No ("delta only") |

### Two-proportion z-test (hallucination rate, error rate)

With `x1` successes out of `n1` for the base and `x2` out of `n2` for the candidate:

```
p1 = x1 / n1          p2 = x2 / n2
pooled = (x1 + x2) / (n1 + n2)
se = sqrt( pooled * (1 - pooled) * (1/n1 + 1/n2) )
z  = (p2 - p1) / se
p-value = 2 * (1 - Phi(|z|))        # two-sided, standard normal
```

Assumptions:

- Each trace is an independent Bernoulli outcome. Traces from the same user or conversation are not independent in practice, which makes the p-value too small (see section 6).
- Both groups have enough successes and failures for the normal approximation to hold. A common rule of thumb is at least 5 of each in both groups. The code does not check this. With very low rates (for example 0 or 1 hallucinations out of 30), the p-value can be unreliable even when the minimum sample size is met.
- If the pooled standard error is 0 (both groups at 0% or both at 100%), the p-value is 1.0.

### Welch-style normal approximation (average latency, average cost)

```
se = sqrt( s1^2 / n1 + s2^2 / n2 )
z  = (m2 - m1) / se
p-value = 2 * (1 - Phi(|z|))        # two-sided, standard normal
```

**Terminology.** This is not a Welch's t-test. A conventional Welch's t-test compares the statistic against a Student t distribution with Welch-Satterthwaite degrees of freedom. ForgeObserver uses Welch's unequal-variance standard error, which is the same as the t-test's, and takes the p-value from the **standard normal distribution**. The accurate name is a Welch-style normal approximation (equivalently, a z-test with unequal variances), and that is the term used throughout this documentation. The practical effect:

- At the minimum sample size (30 per group) the t distribution has noticeably heavier tails, so the normal approximation gives p-values that are slightly too small. A result near the threshold (for example z = 1.98, p = 0.048 under the normal) would sit just above 0.05 under a t distribution.
- The gap shrinks quickly as samples grow. At a few hundred traces per version it is negligible.
- Latency and cost are right-skewed with heavy tails. The test compares means, which a few extreme spans can move. With 30 or more traces per group the central limit theorem usually makes the test acceptable, but a version with a handful of very slow or very expensive outliers can look significantly different on the mean alone.
- If either standard deviation is missing, or either group has fewer than 2 traces, no p-value is produced. If both standard deviations are 0, the p-value is 1.0 when the means match and 0.0 when they differ.

## 3. Why p50, p95 and average tokens have no p-value

These three metrics show the two values and the delta, with the verdict **delta only**. The reasons differ:

- **p50 and p95 latency.** The aggregate query returns the percentile values but no information about how uncertain they are. A significance test for a sample quantile needs a density estimate at that quantile or a resampling method such as a bootstrap, and neither is computed. Reporting a p-value built from the mean's standard deviation would give a number that does not apply to a percentile.
- **Average tokens.** This one is a gap and not a principled exclusion. Average tokens could use the same Welch-style normal approximation as latency if the aggregate query also returned `STDDEV_SAMP(total_tokens)`. It does not today, so only the delta is shown.

Because these metrics have no p-value, they never contribute an `improved` or `regressed` verdict and do not affect the overall verdict (section 5). Treat a large p95 delta as a prompt to look at the traces, not as a conclusion.

## 4. Thresholds and what they mean

**Alpha.** Fixed at 0.05, two-sided. `compare_versions` accepts an `alpha` argument, but the API route does not expose it, so every comparison in the dashboard uses 0.05.

**Minimum sample size.** Each side needs at least `min_samples` observations for a metric, default 30, adjustable per request with `?min_samples=` (2 to 100,000). The count is per metric: hallucination rate uses the number of scored spans, and every other metric uses the number of traces.

Thirty is a conventional floor for the normal approximation to be tolerable. It is not the result of a power calculation. At 30 traces per group, only large effects can reach significance, and a non-significant result at that size says very little about whether a real difference exists. Raise `min_samples` if you want a more conservative gate.

**Insufficient data.** Below the minimum, the metric's verdict is `insufficient_data`, even when a p-value could be computed, and the summary says how many traces are needed. The delta is still shown.

## 5. Verdict rules

### Per metric

Evaluated in this order, and the first matching rule wins:

| Order | Verdict | Condition |
|-------|---------|-----------|
| 1 | `no_data` | Either side has no value for the metric |
| 2 | `insufficient_data` | Either side has fewer than `min_samples` observations |
| 3 | `not_tested` (shown as "delta only") | No p-value for this metric (p50, p95, tokens), or a mean test could not be computed |
| 4 | `no_significant_change` | `p >= alpha`, or the delta is exactly 0 |
| 5 | `improved` | `p < alpha` and `delta < 0` |
| 6 | `regressed` | `p < alpha` and `delta > 0` |

### Overall

Only the four tested metrics (hallucination rate, error rate, average latency, average cost) feed the overall verdict:

| Overall | Condition |
|---------|-----------|
| `mixed` | At least one metric `improved` and at least one `regressed` |
| `regressed` | At least one `regressed`, none `improved` |
| `improved` | At least one `improved`, none `regressed` |
| `insufficient_data` | Nothing improved or regressed, and either version has fewer than `min_samples` **traces** |
| `no_significant_change` | Otherwise |

One known quirk: the overall check uses trace counts, while the hallucination row uses scored counts. A comparison with plenty of traces but fewer than `min_samples` scored responses can therefore show `no_significant_change` overall while the hallucination row says `insufficient_data`. Read the per-metric rows before trusting an overall "no change".

The overall verdict is deliberately not a single winner. When one metric improves and another regresses, as with fewer hallucinations but higher latency, the result is `mixed` and the trade-off is left to the reader.

## 6. Limits you should know about

### Multiple comparisons

No correction is applied. Four metrics are tested at alpha 0.05 each. If none of them had a real difference, the chance that at least one is flagged is up to about 19% (1 - 0.95^4, assuming the metrics were independent; correlated metrics give a somewhat lower figure).

The seeded `support-bot` v3 vs v4 comparison shows the effect. Its p-values are below 0.001 (hallucination), 0.0136 (error rate), below 0.001 (latency) and 0.157 (cost). Under a Bonferroni threshold of 0.05 / 4 = 0.0125, the hallucination and latency results still pass, but the error-rate result (0.0136) would not. If you treat the four metrics as one family, read the error-rate improvement as suggestive.

### Confidence intervals

Not calculated. The dashboard shows point estimates for each metric, the absolute and relative delta, and a p-value. It does not show how wide the plausible range for the difference is. A significant p-value with a small sample can hide a very wide interval. A Wald interval for the difference in proportions and for the difference in means would use the same standard errors already computed, and is a reasonable addition.

### Observational data and causation

Versions are compared on whichever traces happened to run with each version. They are not randomised. Typically version 4 runs after version 3, so any of the following can produce a difference without the prompt being responsible:

- A change in traffic mix, user mix or time of day between the two periods
- A model, provider or upstream data change that happened between releases
- Seasonality, incidents or retries that affected only one period
- Other code changes shipped alongside the new prompt

The dashboard states this under the comparison table. The window selector helps, since comparing only recent traces reduces drift, but it does not randomise anything. Supporting causal claims would need randomised routing between versions, which is listed as future work in [design decisions](design-decisions.md).

### Independence

Both tests treat every trace as an independent observation. Real traffic contains repeated users, multi-turn conversations and retries, which are correlated. That correlation makes the effective sample size smaller than the trace count and the p-values more optimistic than they should be.

### Scored versus all responses

Hallucination scores come from an LLM judge, and only scored spans enter the rate. If scoring lags behind or only some traffic is scored, the rate describes the scored subset. The judge itself has error, and the test does not account for it.

## 7. Worked example

The seeded data in `support-bot` includes this comparison (v3 as base, v4 as candidate, all time):

| Metric | v3 | v4 | p-value | Verdict |
|--------|----|----|---------|---------|
| Error rate | 27 / 279 = 9.68% | 11 / 260 = 4.23% | 0.0136 | improved |

Computed by hand:

```
pooled = (27 + 11) / (279 + 260) = 0.0705
se     = sqrt(0.0705 * 0.9295 * (1/279 + 1/260)) = 0.0221
z      = (0.0423 - 0.0968) / 0.0221 = -2.47
p      = 2 * (1 - Phi(2.47)) = 0.0136
```

The dashboard shows the change as -5.4 percentage points (`-5.446` before rounding) and -56.3% relative. Rounding both rates first and subtracting would give 5.5, which is why the displayed delta is computed from the unrounded rates.

To reproduce it from the repository root:

```python
from packages.versioning.compare import compare_versions

base = {"n": 279, "errors": 27, "scored": 0, "hallucinated": 0}
cand = {"n": 260, "errors": 11, "scored": 0, "hallucinated": 0}
result = compare_versions(base, cand, base_label="v3", cand_label="v4")
print([m for m in result["metrics"] if m["metric"] == "error_rate"])
```

## 8. Where this lives

| What | Where |
|------|-------|
| Statistics and verdict logic | `packages/versioning/compare.py` |
| Per-version aggregate query | `apps/api/services/prompt_service.py` (`version_stats`) |
| API route | `apps/api/routes/prompts.py` (`/prompts/{name}/compare`) |
| Tests | `tests/versioning/test_compare.py` |
| Dashboard view | `apps/web/components/prompts/CompareView.tsx` |
| Live demo port (TypeScript, same logic, synthetic data) | `apps/web/demo/mock/versioning.ts` |

The design rationale is in [design decisions, section 6](design-decisions.md#6-comparing-prompt-versions-with-statistics-and-saying-when-there-is-not-enough-data).
