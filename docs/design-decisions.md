# Design decisions

This is the reasoning behind the choices that shape ForgeObserver, with the trade-off each one accepts and where to find it in the code. It is meant to be read next to the [architecture overview](architecture.md).

Statements here are about what the code does. Where something is my opinion about what I would change, it is labeled that way.

---

## 1. Span ingestion stays off your application's request path

**Decision.** The SDK batches spans and exports them in the background, and posts them to a small ingest service. Ingest authenticates the key, validates the batch, checks the monthly plan cap, pushes the spans onto a Redis list and returns `200` immediately. A separate consumer pops batches and writes them to Postgres.

**Why.** An observability tool that slows down or breaks the application it watches gets removed. Keeping the database off the request path means a slow or unavailable Postgres cannot add latency to an LLM call. A project over its cap gets a `429`, and the SDK drops 4xx responses instead of retrying, so a rejected batch cannot cause a retry storm.

**Trade-offs.**

- **SDK delivery is best effort.** The SDK keeps spans in an in-memory buffer with no size limit and flushes when 10 spans have accumulated or 5 seconds have passed since the last flush, checked each time a span completes. A failed POST (network error or 5xx) is retried up to 3 times with exponential backoff and a 10 second timeout. After that the batch is dropped, and 4xx responses are dropped immediately. A best-effort flush runs at interpreter exit with a 5 second timeout, so a hard kill loses spans that were not yet sent.
- **Synchronous programs.** In an asyncio program the export is scheduled as a background task. When spans are created in code with no running event loop, the export runs on the calling thread, so the call that triggers a flush waits for the POST (up to the timeout, plus retries). This comes from reading `packages/tracing/tracer.py` and `packages/tracing/exporters/http_exporter.py`. It has not been measured.
- The consumer removes a batch from Redis before it writes it. On `SIGTERM` it finishes the batch in hand, and on a database error it puts the batch back at the front of the queue and retries with backoff. A hard kill between the pop and the commit (an out-of-memory kill, or a `SIGKILL` after the drain window) still loses that batch, at most 50 spans. This is documented as a known residual risk in [`incidents.md`](runbooks/incidents.md).
- Spans that fail for data reasons are retried row by row and the bad ones go to a dead-letter list. `scripts/replay_dead_letter.py` moves them back, and the insert ignores duplicates, so replay is safe to repeat.
- If Redis itself is lost, spans that were only queued in memory are lost. Usage counters are re-seeded from Postgres, so at most about a minute of counts disappears.

**Where.** `apps/ingest/main.py`, `apps/worker/worker.py`, `packages/tracing/`, `packages/tracing/exporters/http_exporter.py`.

---

## 2. Split-query analytics: raw spans for the present, rollups for the past

**Decision.** For windows of up to two hours the API reads the raw `spans` table. For longer windows it reads the hourly rollup table for older hours and raw spans for the most recent two hours, then joins the two (`HOURLY_THRESHOLD_HOURS = 2`).

**Why.** Charts over days should not scan millions of rows, but a stat card that says "last hour" should reflect what happened a minute ago. The rollup job runs every 60 seconds, so the in-progress hour is always read from raw spans, and the frontend never sees a gap.

**Trade-offs.**

- **Percentiles do not merge.** For windows longer than two hours the overview's p95 is the highest hourly p95 in the window (`MAX(p95_latency_ms)`), which is an upper bound and not a true p95. The average is request-weighted and exact. The rollup table also stores p50 and p99 for each hour, but the overview endpoint does not expose them, and any percentile derived from hourly rollups is an approximation.
- *My opinion:* storing a small latency histogram per hour would allow close-to-exact percentiles over any window, at the cost of a wider rollup row.

**Where.** `apps/api/services/analytics_service.py`, `packages/analytics/aggregations.py`.

---

## 3. Tenant isolation is enforced by the database

**Decision.** Every data table is protected by row-level security that goes through `projects.org_id`. The API connects as a restricted role (`forge_app`) that does not own the tables. A `ScopedPool` sets `app.org_id` on the connection when it is acquired and clears it when released. If a connection cannot be cleared, it is terminated and never reused.

**Why.** "Remember to add `WHERE org_id = ...`" fails the first time someone forgets. With row-level security a missing filter returns nothing instead of leaking data, because the policy function returns `NULL` when no scope is set, so the default is fail-closed. It matters most for routes that fetch a row by id (a prompt version, an eval suite, an alert rule), which rely on the policy alone.

**Trade-offs.**

- Because those routes rely on RLS alone, the API refuses to start in enforced mode if its database role is a superuser, has `BYPASSRLS`, or owns the tables. An override exists (`FORGE_ALLOW_PRIVILEGED_DB`) and is documented as not recommended.
- Ingest and the workers keep the owner role, so they sit outside RLS. They have to be trusted, and an API key identifies exactly one project: ingest rejects spans that name any other project with `403`.
- The only cross-tenant operations available to `forge_app` are a few `SECURITY DEFINER` functions.
- The migration that introduced tenancy scans the `spans` table once to create projects from existing data, which is slow on a very large table.

**Where.** `data/seed/008_phase8_tenancy.sql`, [`runbooks/tenancy.md`](runbooks/tenancy.md).

---

## 4. A production config guard that refuses to start unsafe

**Decision.** When `FORGE_ENV` is `production` or `staging`, `packages/ops/prodcheck.py` inspects the configuration at startup and refuses to continue if it is unsafe for that environment.

**Why.** Most real incidents in a small SaaS come from configuration, not code. Examples of what the guard looks at: a database host outside a private network without `sslmode=require`, owner credentials present on a runtime service, a Redis URL that crosses a public network without TLS, a missing Clerk configuration, a localhost app URL that would break Stripe return links, a Stripe test key in production, and a missing `STRIPE_PRICE_PRO`.

**Trade-offs.** There is a bypass (`FORGE_SKIP_CONFIG_CHECK`), and using it is reported as a warning at startup. A guard like this only helps for the failure modes someone thought of in advance.

**Where.** `packages/ops/prodcheck.py`.

---

## 5. Alerting that avoids false pages

**Decision.** The alert engine is written around the ways alerting goes wrong:

- **Missing data never fires and never resolves.** If there are too few samples (`min_samples`) or the metric cannot be read, the rule's state is held. A quiet period cannot close a real incident, and an empty window cannot open a fake one.
- **Cooldown.** After an incident resolves, a new breach inside `cooldown_secs` is suppressed, so a metric hovering at the threshold does not flap.
- **One evaluator at a time.** A Postgres advisory lock stops overlapping runs from evaluating the same rules twice.
- **Dry run.** `POST /alerts/evaluate?dry_run=true` reports what would fire without locking, writing or notifying, and the dashboard exposes it as "Check rules now".
- **Pausing a rule resolves its open incident** (`resolved_by = rule_paused`), so incidents are not left dangling.
- **Relative-change rules** compare the current window with the previous one, for metrics where "50% worse than usual" is more useful than a fixed number.

**Why.** An alert system that cries wolf gets muted, and one that stays silent during an outage is worse than none.

**Trade-off.** Holding state on missing data means a total ingest outage looks like "no data", not like an incident. Catching that needs a separate heartbeat (the runbooks describe the consumer heartbeat).

**Where.** `packages/alerts/evaluators/engine.py`, `packages/alerts/metrics.py`.

---

## 6. Comparing prompt versions with statistics, and saying when there is not enough data

**Decision.** `compare` evaluates a base and a candidate version over the traces that ran with each:

- Rates (hallucination rate, error rate) use a two-proportion z-test.
- Means (latency, cost) use a Welch-style normal approximation: Welch's unequal-variance standard error with a p-value from the normal distribution, not from a t distribution. It is not a Welch's t-test.
- Percentiles and token counts are shown as deltas only, with the verdict "delta only".
- Each side needs at least `min_samples` traces (default 30) or the verdict is `insufficient_data`.
- If one metric improves and another regresses, the overall result is `mixed`, not a single winner.

**Why.** "Version 4 feels better" is not evidence. Showing a p-value, a sample size and a verdict per metric keeps the conversation honest, and a refusal to rank on thin data is a feature.

**Trade-off.** Traces are not randomised between versions, because version 4 ran after version 3, not alongside it. A difference can reflect when each version ran (traffic mix, time of day) and not the prompt itself. The dashboard says so under the table, and a proper A/B split would need routing support.

**Prompt diffs** are built for prompts and not for code: text is split into sentences and bullets, units are paired by lexical similarity (threshold 0.45), and each pair is analysed for changes that alter behaviour: a strong instruction softened ("must" to "try to"), a negation flipped, a number changed, a template variable added or removed. A reviewer sees "Numbers changed: 100 to 80" next to the word-level diff.

**Where.** `packages/versioning/compare.py`, `packages/versioning/diff.py`.

---

## 7. Hallucination scoring happens off the hot path

**Decision.** Scoring is a periodic worker task (every 30 seconds) that picks up unscored successful spans, newest first, in small batches. Each response is judged by a Claude model, with inputs truncated to fixed caps, and the result is stored with a score, a severity band and the flagged claims. Optional detectors (retrieval check, self-consistency) can add to the ensemble.

**Why.** Judging adds seconds and money per response, so it must not sit in the request path or in ingest. Newest-first means the dashboard shows recent quality first even when a backlog exists.

**Trade-offs.** Cost and throughput both scale with traffic. There is no sampling, and the default settings cap throughput at roughly 864,000 scored spans a month. That figure is calculated, not measured: 10 spans per run (`FORGE_SCORING_BATCH_SIZE`), one run every 30 seconds, over a 30-day month. It assumes each run finishes within its interval and ignores judge API latency and rate limits. Scores are only as good as the judge model. See the limitations section of the [README](../README.md#status-and-known-limitations).

**Where.** `packages/hallucination/`, `apps/worker/worker.py`.

---

## 8. One token layer, two themes

**Decision.** Every color in the dashboard is a CSS variable defined in `styles/theme.css`. The `colors` object that all components import (`components/ui.tsx`) holds variable references such as `var(--c-surface)`, not hex values. Light is the default, and dark is applied by setting `data-theme="dark"` on `<html>`. A small inline script in the document head applies the saved choice before the first paint, so there is no flash of the wrong theme.

**Why.** The first version of the UI had hex colors baked into the components, so adding a theme would have meant touching every page. With a single token layer, a theme switch is one attribute change with no re-render, charts and badges follow automatically (SVG fills use the same variables), and a third theme would be one more block of variables. Soft badge backgrounds are derived with `color-mix()` from the badge's text color, so no color needs a hand-picked tint.

**The shell.** Layout is a left sidebar (navigation grouped as Observe, Improve and Protect, a global project switcher, and the theme toggle) that collapses into a drawer on narrow screens. The project switcher and the pages share state through the `useProject` hook, so changing the project in the sidebar updates whichever page is open. The same `AppShell` component renders in the real app and in the static demo: the demo build aliases `next/link` and `next/navigation` to small hash-router shims, and the Clerk sign-in controls arrive through a `footer` slot so the demo bundle does not include them.

**Trade-offs.**

- Components are styled with inline styles, which cannot express `:hover`, `:focus` or media queries. Those few rules live in `theme.css` (focus rings, table row hover, button hover, the mobile drawer) and target elements by tag or class.
- `color-mix()` needs a reasonably current browser (Chrome 111, Safari 16.2 and Firefox 113 or later).
- The light palette uses darker greens, reds and ambers than the dark one, because the same color cannot pass the 4.5:1 text-contrast threshold on both a white and a near-black surface. Chart fills use a brighter amber (`--c-amber`) since contrast rules for text do not apply to bars.
- Clerk's own widgets (the organization switcher and user menu) are not themed yet and will stay light.

**Where.** `styles/theme.css`, `components/ui.tsx`, `components/shell/`, `hooks/useTheme.ts`, `lib/theme.ts`.

---

## How the live demo works

The [live demo](../README.md#live-demo) is the real dashboard, not screenshots, and it follows the same light and dark themes. The same page components are bundled with a tiny hash router, and `window.fetch` is intercepted so calls to the API are answered by an in-browser mock instead of a server.

- The mock is typed against the dashboard's API types, so a drifting contract fails type-checking.
- Spans are generated from a seeded random generator, and every number on every screen (overview, traces, alerts, cache, guardrails) is computed from those spans, so the screens agree with each other.
- The prompt diff and prompt compare logic are TypeScript ports of `diff.py` and `compare.py`, and the eval regression rules mirror `runner.py`. The statistics are real, but the data is synthetic and the matching uses a simpler algorithm than Python's `difflib`, so edge cases can differ.
- The story in the data is deliberate: `support-bot` v2 reduces hallucinations, v3 regresses on errors, and v4 is a mixed result (fewer hallucinations and errors, slower).

Source: `apps/web/demo/`. Build with `npm run build:demo` in `apps/web`.

---

## What I would change next

*These are my own judgment calls, not facts about the code.*

1. Exact percentiles from per-hour latency histograms (decision 2).
2. Sampling and a per-plan switch for hallucination scoring, plus a bring-your-own-key option, so cost per customer is bounded (decision 7).
3. A TypeScript SDK, since a large share of LLM applications are written in it.
4. Randomised routing between prompt versions so `compare` can support causal claims (decision 6).
5. Move the consumer to a reliable-queue pattern (pop into a processing list, acknowledge after commit) to close the residual loss window (decision 1).
