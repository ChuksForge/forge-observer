// In-browser stand-in for the ForgeObserver API. It answers the same routes and response shapes as apps/api,
// computing every number from the generated spans so screens stay consistent with each other.
import type {
  AlertIncident, AlertMetric, AlertRule, ApiKeyRow, CostByDay, CostByModel, DashboardSummary,
  EvalSuite, GuardrailViolationRow, LatencyBucket, ModelBreakdown, ProjectRow, PromptSummary, PromptVersionRow,
  TimeSeriesPoint, TraceRow, TrendMetric, VersionTrace,
} from '../../lib/api'
import { id as rid, mulberry32 } from './rng'
import { DEMO_PROJECT, NOW, SPANS, spanById, hallucinationDetail, traceNodes, type DemoSpan } from './spans'
import { PROMPTS, versionId, versionLabel } from './prompts'
import { buildRuns, makeCases, metricsFrom, detectRegressions, regressionReport, SUITES, type RunRecord } from './evals'
import { compareVersions, diffPrompts, extractVariables, type VersionStats } from './versioning'

const HOUR = 3600e3
const DAY = 24 * HOUR
const iso = (ms: number) => new Date(ms).toISOString()
type Res = { status: number; body: unknown }
const ok = (body: unknown): Res => ({ status: 200, body })
const fail = (status: number, detail: unknown): Res => ({ status, body: { detail } })

// ── stats helpers ────────────────────────────────────────────────────────────
const sum = (xs: number[]) => xs.reduce((a, b) => a + b, 0)
const mean = (xs: number[]) => (xs.length ? sum(xs) / xs.length : null)
function sd(xs: number[]): number | null {
  if (xs.length < 2) return null
  const m = sum(xs) / xs.length
  return Math.sqrt(sum(xs.map((x) => (x - m) ** 2)) / (xs.length - 1))
}
function percentile(xs: number[], p: number): number | null {
  if (!xs.length) return null
  const s = [...xs].sort((a, b) => a - b)
  const k = (s.length - 1) * p
  const lo = Math.floor(k)
  const hi = Math.ceil(k)
  return s[lo] + (s[hi] - s[lo]) * (k - lo)
}
const halluc = (s: DemoSpan) => ((s.hallucination_score ?? 0) >= 0.5 ? 1 : 0)
const inRange = (from: number, to: number) => SPANS.filter((s) => s.startedMs >= from && s.startedMs < to)
const hoursParam = (sp: URLSearchParams, def: number) => Math.max(1, Number(sp.get('hours') ?? def) || def)

// ── mutable demo state (resets on reload) ────────────────────────────────────
const METRICS: AlertMetric[] = [
  ['request_count', 'Request count', 'Number of LLM calls in the window.', 'count', 'spans', false],
  ['error_rate', 'Error rate', 'Fraction of calls that ended in error.', 'ratio', 'spans', true],
  ['avg_latency_ms', 'Average latency', 'Mean call latency.', 'ms', 'spans', true],
  ['p95_latency_ms', 'p95 latency', '95th percentile call latency.', 'ms', 'spans', true],
  ['p99_latency_ms', 'p99 latency', '99th percentile call latency.', 'ms', 'spans', true],
  ['total_cost_usd', 'Total cost', 'Sum of call cost in the window.', 'usd', 'spans', true],
  ['cost_per_request', 'Cost per request', 'Mean cost of a call.', 'usd', 'spans', true],
  ['hallucination_rate', 'Hallucination rate', 'Fraction of scored calls with hallucination score >= 0.5.', 'ratio', 'spans', true],
  ['avg_hallucination_score', 'Average hallucination score', 'Mean hallucination score of scored calls.', 'score', 'spans', true],
  ['eval_accuracy', 'Eval accuracy', 'Accuracy of the latest completed eval run.', 'ratio', 'eval', false],
  ['eval_relevance', 'Eval relevance', 'Relevance of the latest completed eval run.', 'ratio', 'eval', false],
  ['eval_pass_rate', 'Eval pass rate', 'Pass rate of the latest completed eval run.', 'ratio', 'eval', false],
  ['eval_regression_count', 'Eval regressions', 'Number of regressions flagged on the latest completed eval run.', 'count', 'eval', false],
].map(([name, label, description, unit, source, ms]) => ({
  name: name as string, label: label as string, description: description as string, unit: unit as string, source: source as string,
  supports_relative: name !== 'eval_regression_count', min_samples_applies: ms as boolean,
}))

function rule(n: Partial<AlertRule> & Pick<AlertRule, 'id' | 'name' | 'metric' | 'operator' | 'threshold'>): AlertRule {
  return {
    project_id: DEMO_PROJECT, window_secs: 300, mode: 'absolute', severity: 'warning', min_samples: 5, cooldown_secs: 300,
    notify_on_resolve: true, channel: 'slack', channel_target: { url: 'https://hooks.slack.com/…k2Qx' }, active: true,
    created_at: iso(NOW - 12 * DAY), updated_at: iso(NOW - 12 * DAY), ...n,
  }
}
const incident = (n: Partial<AlertIncident> & Pick<AlertIncident, 'id' | 'rule_id' | 'rule_name' | 'metric' | 'operator' | 'threshold' | 'fired_at' | 'peak_value'>): AlertIncident => ({
  project_id: DEMO_PROJECT, mode: 'absolute', severity: 'warning', metric_value: n.peak_value, last_value: n.peak_value, resolved_at: null, resolved_by: null,
  last_evaluated_at: iso(NOW - 60e3), notification_sent: true, notification_attempts: 1, notification_error: null, resolve_notified: false, ...n,
})

const state = {
  runs: buildRuns() as RunRecord[],
  suites: [...SUITES] as EvalSuite[],
  rules: [
    rule({ id: 'rule-errors', name: 'High error rate', metric: 'error_rate', operator: 'gt', threshold: 0.05, severity: 'critical' }),
    rule({ id: 'rule-hallucination', name: 'Hallucination spike', metric: 'hallucination_rate', operator: 'gt', threshold: 0.1, window_secs: 3600, severity: 'critical',
      channel: 'email', channel_target: { to: ['ml-team@example.com'] } }),
    rule({ id: 'rule-p95', name: 'p95 latency regression', metric: 'p95_latency_ms', operator: 'gt', threshold: 50, mode: 'relative_change', window_secs: 3600,
      channel: 'webhook', channel_target: { url: 'https://ops.example.com/hooks/…' }, notify_on_resolve: false }),
    rule({ id: 'rule-eval', name: 'Eval pass rate drop', metric: 'eval_pass_rate', operator: 'lt', threshold: 0.75, window_secs: 60, min_samples: 1 }),
    rule({ id: 'rule-cost', name: 'Daily cost guard', metric: 'total_cost_usd', operator: 'gt', threshold: 25, window_secs: 86400, active: false }),
  ] as AlertRule[],
  incidents: [
    incident({ id: 'inc-1', rule_id: 'rule-errors', rule_name: 'High error rate', metric: 'error_rate', operator: 'gt', threshold: 0.05, severity: 'critical',
      fired_at: iso(NOW - 2 * HOUR), peak_value: 0.121, last_value: 0.083 }),
    incident({ id: 'inc-2', rule_id: 'rule-p95', rule_name: 'p95 latency regression', metric: 'p95_latency_ms', operator: 'gt', threshold: 50, mode: 'relative_change',
      fired_at: iso(NOW - 30 * HOUR), peak_value: 71.4, resolved_at: iso(NOW - 28 * HOUR), resolved_by: 'system', last_value: 12.3 }),
    incident({ id: 'inc-3', rule_id: 'rule-hallucination', rule_name: 'Hallucination spike', metric: 'hallucination_rate', operator: 'gt', threshold: 0.1, severity: 'critical',
      fired_at: iso(NOW - 4.1 * DAY), peak_value: 0.142, resolved_at: iso(NOW - 3.9 * DAY), resolved_by: 'system', last_value: 0.081 }),
    incident({ id: 'inc-4', rule_id: 'rule-eval', rule_name: 'Eval pass rate drop', metric: 'eval_pass_rate', operator: 'lt', threshold: 0.75,
      fired_at: iso(NOW - 5 * DAY), peak_value: 0.625, resolved_at: iso(NOW - 3 * DAY), resolved_by: 'system', last_value: 0.667, notification_sent: false,
      notification_attempts: 3, notification_error: 'webhook returned HTTP 500' }),
    incident({ id: 'inc-5', rule_id: 'rule-errors', rule_name: 'High error rate', metric: 'error_rate', operator: 'gt', threshold: 0.05, severity: 'critical',
      fired_at: iso(NOW - 4.4 * DAY), peak_value: 0.094, resolved_at: iso(NOW - 4.2 * DAY), resolved_by: 'system', last_value: 0.041 }),
  ] as AlertIncident[],
  projects: [
    { id: 'proj-1', name: 'Demo chatbot', slug: 'demo-chatbot', key: 'demo-chatbot', description: 'Support bot, summarizer and SQL agent.', created_at: iso(NOW - 14 * DAY) },
    { id: 'proj-2', name: 'Internal tools', slug: 'internal-tools', key: 'internal-tools', description: null, created_at: iso(NOW - 9 * DAY) },
  ] as ProjectRow[],
  keys: [
    { id: 'key-1', key_prefix: 'fobs_live_a1b2', name: 'production ingest', scopes: ['ingest'], last_used_at: iso(NOW - 40e3), expires_at: null, revoked: false,
      created_at: iso(NOW - 14 * DAY), created_by: 'christian', project_key: 'demo-chatbot', project_name: 'Demo chatbot' },
    { id: 'key-2', key_prefix: 'fobs_live_c3d4', name: 'dashboard read', scopes: ['read'], last_used_at: iso(NOW - 3 * HOUR), expires_at: iso(NOW + 60 * DAY), revoked: false,
      created_at: iso(NOW - 6 * DAY), created_by: 'christian', project_key: 'demo-chatbot', project_name: 'Demo chatbot' },
  ] as ApiKeyRow[],
  cacheEntries: 412,
}

// ── metric evaluation for alerts ─────────────────────────────────────────────
function spanMetric(name: string, spans: DemoSpan[]): { value: number | null; samples: number } {
  const lat = spans.map((s) => s.latency_ms)
  const scored = spans.filter((s) => s.hallucination_score !== null)
  switch (name) {
    case 'request_count': return { value: spans.length, samples: spans.length }
    case 'error_rate': return { value: spans.length ? spans.filter((s) => s.status === 'error').length / spans.length : null, samples: spans.length }
    case 'avg_latency_ms': return { value: mean(lat), samples: spans.length }
    case 'p95_latency_ms': return { value: percentile(lat, 0.95), samples: spans.length }
    case 'p99_latency_ms': return { value: percentile(lat, 0.99), samples: spans.length }
    case 'total_cost_usd': return { value: sum(spans.map((s) => s.cost_usd)), samples: spans.length }
    case 'cost_per_request': return { value: mean(spans.map((s) => s.cost_usd)), samples: spans.length }
    case 'hallucination_rate': return { value: scored.length ? sum(scored.map(halluc)) / scored.length : null, samples: scored.length }
    case 'avg_hallucination_score': return { value: mean(scored.map((s) => s.hallucination_score ?? 0)), samples: scored.length }
    default: return { value: null, samples: 0 }
  }
}
function latestEval(): RunRecord | undefined {
  return state.runs.filter((r) => r.run.status === 'completed').sort((a, b) => +new Date(b.run.completed_at ?? 0) - +new Date(a.run.completed_at ?? 0))[0]
}
function readRule(r: AlertRule): { value: number | null; samples: number } {
  if (r.metric.startsWith('eval_')) {
    const e = latestEval()
    if (!e) return { value: null, samples: 0 }
    const m = e.run.metrics ?? {}
    const v = r.metric === 'eval_accuracy' ? m.accuracy : r.metric === 'eval_relevance' ? m.relevance : r.metric === 'eval_pass_rate' ? m.pass_rate : (e.run.regressions ?? []).length
    return { value: v ?? null, samples: e.run.total_cases }
  }
  const end = NOW
  const cur = spanMetric(r.metric, inRange(end - r.window_secs * 1000, end))
  if (r.mode !== 'relative_change') return cur
  const prev = spanMetric(r.metric, inRange(end - 2 * r.window_secs * 1000, end - r.window_secs * 1000))
  if (cur.value === null || prev.value === null || prev.value === 0) return { value: null, samples: cur.samples }
  return { value: ((cur.value - prev.value) / prev.value) * 100, samples: cur.samples }
}
const compare = (op: string, v: number, t: number) => (op === 'gt' ? v > t : op === 'gte' ? v >= t : op === 'lt' ? v < t : op === 'lte' ? v <= t : v === t)

function maskTarget(channel: string, cfg: Record<string, unknown>): Record<string, unknown> {
  if (channel === 'email') return { to: cfg.to }
  const url = String(cfg.url ?? '')
  return url ? { url: url.slice(0, 28) + '…' } : {}
}

function validateRule(b: Record<string, unknown>): string[] {
  const errs: string[] = []
  if (!String(b.name ?? '').trim()) errs.push('name is required')
  if (!METRICS.some((m) => m.name === b.metric)) errs.push(`unknown metric: ${String(b.metric)}`)
  if (typeof b.threshold !== 'number' || !Number.isFinite(b.threshold)) errs.push('threshold must be a finite number')
  const w = Number(b.window_secs)
  if (!(w >= 60 && w <= 86400)) errs.push('window_secs must be between 60 and 86400')
  const cfg = (b.channel_config ?? {}) as Record<string, unknown>
  if (b.channel === 'slack' && cfg.url && !String(cfg.url).startsWith('https://hooks.slack.com/')) errs.push('slack url must start with https://hooks.slack.com/')
  if (b.channel === 'email' && (!Array.isArray(cfg.to) || cfg.to.length === 0 || !cfg.to.every((x) => String(x).includes('@')))) errs.push('email needs at least one valid recipient')
  if (b.channel === 'webhook' && !/^https?:\/\//.test(String(cfg.url ?? ''))) errs.push('webhook url must start with http:// or https://')
  return errs
}

// ── router ───────────────────────────────────────────────────────────────────
const toRow = (s: DemoSpan): TraceRow => ({
  span_id: s.span_id, trace_id: s.trace_id, project_id: s.project_id, name: s.name, kind: s.kind, status: s.status, model: s.model, provider: s.provider,
  latency_ms: s.latency_ms, total_tokens: s.total_tokens, cost_usd: s.cost_usd, hallucination_score: s.hallucination_score, started_at: s.started_at,
  error: s.error, prompt_version: s.prompt_version,
} as TraceRow)

function trend(metric: string, cur: number, prev: number): TrendMetric {
  const delta = cur - prev
  const pct = prev === 0 ? (cur === 0 ? 0 : 100) : (delta / prev) * 100
  return { metric, current: cur, previous: prev, delta, pct_change: Number(pct.toFixed(2)), direction: Math.abs(pct) < 0.5 ? 'flat' : delta > 0 ? 'up' : 'down' }
}

function overviewOf(spans: DemoSpan[]) {
  const lat = spans.map((s) => s.latency_ms)
  return {
    total_requests: spans.length, avg_latency_ms: Math.round(mean(lat) ?? 0), p95_latency_ms: Math.round(percentile(lat, 0.95) ?? 0),
    total_cost_usd: Number(sum(spans.map((s) => s.cost_usd)).toFixed(6)), total_tokens: sum(spans.map((s) => s.total_tokens)),
    hallucination_rate: spans.length ? sum(spans.map(halluc)) / spans.length : 0,
    error_rate: spans.length ? spans.filter((s) => s.status === 'error').length / spans.length : 0,
    flagged_count: spans.filter((s) => (s.hallucination_score ?? 0) >= 0.7).length,
  }
}

function versionStats(spans: DemoSpan[]): VersionStats {
  const okSpans = spans.filter((s) => s.status === 'ok')
  const scored = spans.filter((s) => s.hallucination_score !== null)
  const lat = okSpans.map((s) => s.latency_ms)
  const cost = okSpans.map((s) => s.cost_usd)
  return {
    n: spans.length, scored: scored.length, hallucinated: sum(scored.map(halluc)), errors: spans.filter((s) => s.status === 'error').length,
    avg_latency_ms: mean(lat), sd_latency_ms: sd(lat), avg_cost_usd: mean(cost), sd_cost_usd: sd(cost),
    p50_latency_ms: percentile(lat, 0.5), p95_latency_ms: percentile(lat, 0.95), avg_tokens: mean(okSpans.map((s) => s.total_tokens)),
  }
}

function findVersion(vid: string) {
  for (const p of PROMPTS) for (const v of p.versions) if (versionId(p.name, v.seq) === vid) return { p, v }
  return null
}
const hash = (s: string) => { let h = 2166136261; for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619) } return (h >>> 0).toString(16).padStart(8, '0').repeat(2) }

function versionRow(p: (typeof PROMPTS)[number], seq: number, empty: boolean): PromptVersionRow {
  const v = p.versions.find((x) => x.seq === seq)!
  const used = empty ? [] : SPANS.filter((s) => s.promptName === p.name && s.promptSeq === seq)
  return {
    id: versionId(p.name, seq), project_id: DEMO_PROJECT, name: p.name, version: versionLabel(seq), version_seq: seq, content_hash: hash(v.content),
    parent_id: seq > 1 ? versionId(p.name, seq - 1) : null, parent_version: seq > 1 ? versionLabel(seq - 1) : null, description: v.description,
    variables: extractVariables(v.content), metadata: {}, created_at: iso(NOW - v.ageHours * HOUR),
    trace_count: used.length, last_used: used.length ? iso(used[0].startedMs) : null, content: v.content,
  }
}

export function handle(method: string, url: URL, bodyText: string | null): Res {
  const path = url.pathname.replace(/^\/api\/v1/, '')
  const q = url.searchParams
  const body = bodyText ? (JSON.parse(bodyText) as Record<string, unknown>) : {}
  const project = q.get('project_id')
  const empty = project !== null && project !== '' && project !== DEMO_PROJECT
  const spans = empty ? [] : SPANS
  let m: RegExpMatchArray | null

  // analytics
  if (path === '/analytics/summary') {
    const hours = hoursParam(q, 24)
    const to = NOW
    const from = to - hours * HOUR
    const cur = spans.filter((s) => s.startedMs >= from)
    const prev = spans.filter((s) => s.startedMs >= from - hours * HOUR && s.startedMs < from)
    const o = overviewOf(cur)
    const p = overviewOf(prev)
    const buckets = new Map<number, DemoSpan[]>()
    for (const s of cur) { const k = Math.floor(s.startedMs / HOUR) * HOUR; buckets.set(k, [...(buckets.get(k) ?? []), s]) }
    const timeseries: TimeSeriesPoint[] = [...buckets.entries()].sort((a, b) => a[0] - b[0]).map(([k, xs]) => ({
      bucket: iso(k), request_count: xs.length, avg_latency_ms: xs.length ? Math.round(mean(xs.map((x) => x.latency_ms)) ?? 0) : null,
      total_cost_usd: Number(sum(xs.map((x) => x.cost_usd)).toFixed(6)), hallucination_rate: sum(xs.map(halluc)) / xs.length,
      error_rate: xs.filter((x) => x.status === 'error').length / xs.length,
    }))
    const byModel = new Map<string, DemoSpan[]>()
    for (const s of cur) byModel.set(s.model, [...(byModel.get(s.model) ?? []), s])
    const models: ModelBreakdown[] = [...byModel.entries()].map(([model, xs]) => {
      const sc = xs.filter((x) => x.hallucination_score !== null)
      return { model, request_count: xs.length, total_cost_usd: Number(sum(xs.map((x) => x.cost_usd)).toFixed(6)), avg_latency_ms: Math.round(mean(xs.map((x) => x.latency_ms)) ?? 0),
        hallucination_rate: sc.length ? sum(sc.map(halluc)) / sc.length : null, total_tokens: sum(xs.map((x) => x.total_tokens)) }
    }).sort((a, b) => b.request_count - a.request_count)
    const trends: Record<string, TrendMetric> = cur.length ? {
      request_count: trend('request_count', o.total_requests, p.total_requests), total_cost_usd: trend('total_cost_usd', o.total_cost_usd, p.total_cost_usd),
      avg_latency_ms: trend('avg_latency_ms', o.avg_latency_ms, p.avg_latency_ms), hallucination_rate: trend('hallucination_rate', o.hallucination_rate, p.hallucination_rate),
    } : {}
    const out: DashboardSummary = { overview: o, trends, timeseries, models, as_of: iso(NOW) }
    return ok(out)
  }
  if (path === '/analytics/latency/histogram') {
    const from = NOW - hoursParam(q, 24) * HOUR
    const edges: [number, string][] = [[500, '0–500ms'], [1000, '500ms–1s'], [1500, '1s–1.5s'], [2000, '1.5s–2s'], [3000, '2s–3s'], [4000, '3s–4s'], [Infinity, '4s+']]
    const counts = new Map<string, number>()
    for (const s of spans.filter((x) => x.startedMs >= from)) counts.set(edges.find(([e]) => s.latency_ms < e)![1], (counts.get(edges.find(([e]) => s.latency_ms < e)![1]) ?? 0) + 1)
    const out: LatencyBucket[] = edges.filter(([, l]) => counts.has(l)).map(([, l]) => ({ bucket: l, count: counts.get(l) ?? 0 }))
    return ok(out)
  }
  if (path === '/analytics/cost') {
    const from = NOW - hoursParam(q, 24 * 30) * HOUR
    const xs = spans.filter((s) => s.startedMs >= from)
    if (q.get('group_by') === 'model') {
      const g = new Map<string, DemoSpan[]>()
      for (const s of xs) g.set(s.model, [...(g.get(s.model) ?? []), s])
      const out: CostByModel[] = [...g.entries()].map(([model, ys]) => ({ model, provider: ys[0].provider, request_count: ys.length,
        total_cost_usd: Number(sum(ys.map((y) => y.cost_usd)).toFixed(6)), total_input_tokens: sum(ys.map((y) => y.input_tokens)), total_output_tokens: sum(ys.map((y) => y.output_tokens)) }))
        .sort((a, b) => (b.total_cost_usd ?? 0) - (a.total_cost_usd ?? 0))
      return ok(out)
    }
    const g = new Map<number, DemoSpan[]>()
    for (const s of xs) { const k = Math.floor(s.startedMs / DAY) * DAY; g.set(k, [...(g.get(k) ?? []), s]) }
    const out: CostByDay[] = [...g.entries()].sort((a, b) => a[0] - b[0]).map(([k, ys]) => ({ day: iso(k), total_cost_usd: Number(sum(ys.map((y) => y.cost_usd)).toFixed(6)),
      request_count: ys.length, total_tokens: sum(ys.map((y) => y.total_tokens)) }))
    return ok(out)
  }

  // traces
  if (path === '/traces' && method === 'GET') {
    const from = NOW - hoursParam(q, 24) * HOUR
    let xs = spans.filter((s) => s.startedMs >= from)
    const st = q.get('status')
    if (st === 'flagged') xs = xs.filter((s) => (s.hallucination_score ?? 0) >= 0.7)
    else if (st) xs = xs.filter((s) => s.status === st)
    const model = q.get('model')
    if (model) xs = xs.filter((s) => s.model === model)
    const search = (q.get('search') ?? '').toLowerCase()
    if (search) xs = xs.filter((s) => s.prompt.toLowerCase().includes(search))
    const size = Math.min(200, Number(q.get('page_size') ?? 50) || 50)
    const page = Math.max(1, Number(q.get('page') ?? 1) || 1)
    return ok({ spans: xs.slice((page - 1) * size, page * size).map(toRow), total: xs.length, page, page_size: size })
  }
  if ((m = path.match(/^\/traces\/([^/]+)\/hallucination$/))) {
    const s = spanById.get(m[1]); return s ? ok(hallucinationDetail(s)) : fail(404, 'span not found')
  }
  if ((m = path.match(/^\/traces\/([^/]+)\/rescore$/)) && method === 'POST') {
    return spanById.has(m[1]) ? { status: 202, body: { status: 'queued', span_id: m[1], task_id: rid(mulberry32(7), 'task_') } } : fail(404, 'span not found')
  }
  if ((m = path.match(/^\/traces\/([^/]+)\/spans$/))) return ok({ trace_id: m[1], spans: traceNodes(m[1]) })
  if ((m = path.match(/^\/traces\/([^/]+)$/))) { const s = spanById.get(m[1]); return s ? ok(s) : fail(404, 'span not found') }

  // evals
  if (path === '/evals/suites' && method === 'GET') return ok(empty ? [] : state.suites)
  if (path === '/evals/suites' && method === 'POST') {
    const name = String(body.name ?? '').trim()
    if (!name) return fail(422, 'name is required')
    const s: EvalSuite = { id: 'suite-' + rid(mulberry32(state.suites.length + 3), '', 6), project_id: DEMO_PROJECT, name, description: (body.description as string) ?? null,
      dataset_path: (body.dataset_path as string) ?? null, created_at: iso(Date.now()) }
    state.suites.push(s)
    return { status: 201, body: s }
  }
  if (path === '/evals/runs' && method === 'GET') {
    const sid = q.get('suite_id')
    const xs = (empty ? [] : state.runs).filter((r) => !sid || r.run.suite_id === sid).sort((a, b) => +new Date(b.run.created_at) - +new Date(a.run.created_at))
    return ok(xs.slice(0, Number(q.get('limit') ?? 25)).map((r) => r.run))
  }
  if (path === '/evals/runs' && method === 'POST') {
    const suite = state.suites.find((s) => s.id === body.suite_id)
    if (!suite) return fail(404, 'suite not found')
    const runId = 'run-live-' + (state.runs.length + 1)
    const now = Date.now()
    const rec: RunRecord = { cases: [], run: { id: runId, suite_id: suite.id, suite_name: suite.name, project_id: DEMO_PROJECT, prompt_version: (body.prompt_version as string) ?? null,
      status: 'running', total_cases: 24, passed_cases: null, metrics: null, regressions: null, started_at: iso(now), completed_at: null, created_at: iso(now) } }
    state.runs.push(rec)
    setTimeout(() => {
      rec.cases = makeCases(runId, now % 100000, 0.86, 1050)
      rec.run.metrics = metricsFrom(rec.cases)
      rec.run.passed_cases = rec.cases.filter((c) => c.passed).length
      rec.run.status = 'completed'
      rec.run.completed_at = iso(Date.now())
      const prev = state.runs.filter((x) => x.run.suite_id === suite.id && x.run.status === 'completed' && x !== rec)
        .sort((a, b) => +new Date(b.run.completed_at ?? 0) - +new Date(a.run.completed_at ?? 0))[0]
      rec.run.regressions = detectRegressions(rec.run.metrics, prev?.run.metrics ?? null)
    }, 6000)
    return { status: 202, body: { status: 'queued', task_id: 'task_' + runId, run_id: runId, message: 'Run queued (demo: finishes in a few seconds).' } }
  }
  if ((m = path.match(/^\/evals\/runs\/([^/]+)\/(cases|regression)$/))) {
    const rec = state.runs.find((r) => r.run.id === m![1])
    if (!rec) return fail(404, 'run not found')
    return m[2] === 'cases' ? ok({ run_id: rec.run.id, cases: rec.cases, total: rec.cases.length }) : ok(regressionReport(state.runs, rec))
  }
  if ((m = path.match(/^\/evals\/runs\/([^/]+)$/))) { const rec = state.runs.find((r) => r.run.id === m![1]); return rec ? ok(rec.run) : fail(404, 'run not found') }

  // alerts
  if (path === '/alerts/metrics') return ok(METRICS)
  if (path === '/alerts/rules' && method === 'GET') return ok(empty ? [] : state.rules)
  if (path === '/alerts/rules' && method === 'POST') {
    const errs = validateRule(body)
    if (errs.length) return fail(422, { errors: errs })
    const cfg = (body.channel_config ?? {}) as Record<string, unknown>
    const r: AlertRule = rule({ id: 'rule-' + (state.rules.length + 1) + '-' + Math.floor(Date.now() % 10000), name: String(body.name), metric: String(body.metric), operator: String(body.operator),
      threshold: Number(body.threshold), window_secs: Number(body.window_secs), mode: body.mode as AlertRule['mode'], severity: body.severity as AlertRule['severity'],
      min_samples: Number(body.min_samples), cooldown_secs: Number(body.cooldown_secs), notify_on_resolve: Boolean(body.notify_on_resolve), channel: body.channel as AlertRule['channel'],
      channel_target: maskTarget(String(body.channel), cfg), created_at: iso(Date.now()), updated_at: iso(Date.now()) })
    state.rules.unshift(r)
    return { status: 201, body: r }
  }
  if ((m = path.match(/^\/alerts\/rules\/([^/]+)\/toggle$/))) {
    const r = state.rules.find((x) => x.id === m![1]); if (!r) return fail(404, 'rule not found')
    r.active = !r.active; return ok(r)
  }
  if ((m = path.match(/^\/alerts\/rules\/([^/]+)\/test$/))) {
    return state.rules.some((x) => x.id === m![1]) ? ok({ ok: true, detail: 'Test notification delivered (demo: nothing was actually sent).', status_code: 200 }) : fail(404, 'rule not found')
  }
  if ((m = path.match(/^\/alerts\/rules\/([^/]+)$/))) {
    const idx = state.rules.findIndex((x) => x.id === m![1]); if (idx < 0) return fail(404, 'rule not found')
    if (method === 'DELETE') { state.rules.splice(idx, 1); return { status: 204, body: null } }
    if (method === 'PATCH') {
      const cur = state.rules[idx]
      const merged = { ...cur, ...body, channel_config: body.channel_config ?? {} } as Record<string, unknown>
      const errs = validateRule({ ...merged, channel: body.channel ?? cur.channel, metric: body.metric ?? cur.metric })
      if (errs.length) return fail(422, { errors: errs })
      const next: AlertRule = { ...cur, ...(body as Partial<AlertRule>), updated_at: iso(Date.now()) }
      if (body.channel_config) next.channel_target = maskTarget(String(next.channel), body.channel_config as Record<string, unknown>)
      delete (next as unknown as Record<string, unknown>).channel_config
      state.rules[idx] = next
      return ok(next)
    }
  }
  if (path === '/alerts/incidents') {
    const st = q.get('status') ?? 'open'
    const xs = (empty ? [] : state.incidents).filter((i) => st === 'all' || (st === 'open' ? !i.resolved_at : !!i.resolved_at)).sort((a, b) => +new Date(b.fired_at) - +new Date(a.fired_at))
    return ok(xs)
  }
  if ((m = path.match(/^\/alerts\/incidents\/([^/]+)\/resolve$/))) {
    const i = state.incidents.find((x) => x.id === m![1]); if (!i) return fail(404, 'incident not found')
    i.resolved_at = iso(Date.now()); i.resolved_by = 'you (demo)'; return ok(i)
  }
  if (path === '/alerts/evaluate') {
    const details = state.rules.filter((r) => r.active).map((r) => {
      const { value, samples } = readRule(r)
      const enough = samples >= r.min_samples || r.metric.startsWith('eval_')
      const breached = value !== null && enough && compare(r.operator, value, r.threshold)
      const open = state.incidents.some((i) => i.rule_id === r.id && !i.resolved_at)
      return { rule_id: r.id, name: r.name, metric: r.metric, status: value === null || !enough ? 'insufficient_data' : breached ? 'breached' : 'ok',
        action: open ? (breached ? 'kept_open' : 'resolve') : breached ? 'fire' : 'none', value: value === null ? null : Number(value.toFixed(4)), samples, reason: !enough ? 'not enough samples' : null }
    })
    return ok({ dry_run: q.get('dry_run') === 'true', skipped_locked: false, evaluated: details.length, fired: details.filter((d) => d.action === 'fire').length,
      resolved: details.filter((d) => d.action === 'resolve').length, kept_open: details.filter((d) => d.action === 'kept_open').length, suppressed: 0,
      insufficient_data: details.filter((d) => d.status === 'insufficient_data').length, errors: 0, notifications_sent: 0, notifications_failed: 0, retried: 0, details })
  }

  // prompts
  if (path === '/prompts') {
    const out: PromptSummary[] = empty ? [] : PROMPTS.map((p) => {
      const latest = p.versions[p.versions.length - 1]
      const used = SPANS.filter((s) => s.promptName === p.name)
      return { name: p.name, version_count: p.versions.length, updated_at: iso(NOW - latest.ageHours * HOUR), latest_id: versionId(p.name, latest.seq),
        latest_version: versionLabel(latest.seq), trace_count: used.length, last_used: used.length ? iso(used[0].startedMs) : null }
    })
    return ok({ prompts: out })
  }
  if ((m = path.match(/^\/prompts\/([^/]+)\/versions$/))) {
    const p = PROMPTS.find((x) => x.name === decodeURIComponent(m![1]))
    if (!p || empty) return ok({ name: decodeURIComponent(m[1]), versions: [] })
    return ok({ name: p.name, versions: [...p.versions].reverse().map((v) => versionRow(p, v.seq, false)) })
  }
  if ((m = path.match(/^\/prompt-versions\/([^/]+)\/traces$/))) {
    const f = findVersion(m[1]); if (!f) return fail(404, 'version not found')
    const limit = Number(q.get('limit') ?? 25)
    const offset = Number(q.get('offset') ?? 0)
    const xs = SPANS.filter((s) => s.promptName === f.p.name && s.promptSeq === f.v.seq).slice(offset, offset + limit)
    const traces: VersionTrace[] = xs.map((s) => ({ span_id: s.span_id, trace_id: s.trace_id, model: s.model, status: s.status, latency_ms: s.latency_ms, cost_usd: s.cost_usd,
      total_tokens: s.total_tokens, hallucination_score: s.hallucination_score, started_at: s.started_at, error: s.error,
      prompt_preview: s.prompt.slice(0, 140), response_preview: s.response.slice(0, 140) }))
    return ok({ traces, limit, offset })
  }
  if ((m = path.match(/^\/prompt-versions\/([^/]+)$/))) { const f = findVersion(m[1]); return f ? ok(versionRow(f.p, f.v.seq, false)) : fail(404, 'version not found') }
  if ((m = path.match(/^\/prompts\/([^/]+)\/diff$/))) {
    const a = findVersion(q.get('from') ?? ''); const b = findVersion(q.get('to') ?? '')
    if (!a || !b) return fail(404, 'version not found')
    return ok({ name: a.p.name, from: versionId(a.p.name, a.v.seq), to: versionId(b.p.name, b.v.seq), ...diffPrompts(a.v.content, b.v.content) })
  }
  if ((m = path.match(/^\/prompts\/([^/]+)\/compare$/))) {
    const a = findVersion(q.get('base') ?? ''); const b = findVersion(q.get('candidate') ?? '')
    if (!a || !b) return fail(404, 'version not found')
    const win = q.get('window_hours') ? Number(q.get('window_hours')) : null
    const from = win ? NOW - win * HOUR : 0
    const pick = (f: NonNullable<ReturnType<typeof findVersion>>) => SPANS.filter((s) => s.promptName === f.p.name && s.promptSeq === f.v.seq && s.startedMs >= from)
    const minSamples = Number(q.get('min_samples') ?? 30) || 30
    const res = compareVersions(versionStats(pick(a)), versionStats(pick(b)), versionLabel(a.v.seq), versionLabel(b.v.seq), minSamples)
    return ok({ name: a.p.name, base_id: versionId(a.p.name, a.v.seq), candidate_id: versionId(b.p.name, b.v.seq), window_hours: win, ...res })
  }

  // cache
  if (path === '/cache/overview') {
    const hours = hoursParam(q, 24 * 7)
    const days = Math.min(30, Math.ceil(hours / 24))
    const daily = []
    const r = mulberry32(99)
    for (let d = days - 1; d >= 0; d--) {
      const day = Math.floor((NOW - d * DAY) / DAY) * DAY
      const xs = spans.filter((s) => Math.floor(s.startedMs / DAY) * DAY === day)
      const lookups = Math.round(xs.length * 0.6)
      const rate = 0.16 + 0.2 * (1 - d / 14) + (r() - 0.5) * 0.04
      const hits = empty ? 0 : Math.round(lookups * Math.max(0.05, rate))
      daily.push({ day: iso(day).slice(0, 10), hits, misses: empty ? 0 : lookups - hits, saved_usd: Number((hits * (mean(xs.map((x) => x.cost_usd)) ?? 0)).toFixed(4)) })
    }
    const hits = sum(daily.map((x) => x.hits))
    const misses = sum(daily.map((x) => x.misses))
    return ok({ project_id: project ?? DEMO_PROJECT, hours, hits, misses, exact_hits: Math.round(hits * 0.55), lookups: hits + misses,
      hit_rate: hits + misses ? hits / (hits + misses) : null, saved_usd: Number(sum(daily.map((x) => x.saved_usd)).toFixed(4)), daily })
  }
  if (path === '/cache/stats') {
    return ok({ project_id: project ?? DEMO_PROJECT, model: q.get('model'), entries: empty ? 0 : state.cacheEntries, hits: empty ? 0 : 1286,
      saved_usd: empty ? 0 : 3.42, entries_with_hits: empty ? 0 : Math.round(state.cacheEntries * 0.38) })
  }
  if (path === '/cache' && method === 'DELETE') { const deleted = state.cacheEntries; state.cacheEntries = 0; return ok({ deleted }) }

  // guardrails
  if (path === '/guardrails/summary') {
    const hours = hoursParam(q, 24 * 7)
    const xs = spans.filter((s) => s.startedMs >= NOW - hours * HOUR)
    const kinds = new Map<string, { kind: string; stage: string; action: string; count: number }>()
    const days = new Map<number, { blocked: number; redacted: number; flagged: number }>()
    for (const s of xs) for (const g of s.guard) {
      const k = `${g.kind}|${g.stage}|${g.action}`
      const e = kinds.get(k) ?? { kind: g.kind, stage: g.stage, action: g.action, count: 0 }
      e.count++; kinds.set(k, e)
      const d = Math.floor(s.startedMs / DAY) * DAY
      const de = days.get(d) ?? { blocked: 0, redacted: 0, flagged: 0 }
      if (g.action === 'block') de.blocked++; else if (g.action === 'redact') de.redacted++; else de.flagged++
      days.set(d, de)
    }
    return ok({ project_id: project ?? DEMO_PROJECT, hours, total_spans: xs.length, spans_with_activity: xs.filter((s) => s.guard.length).length,
      blocked_spans: xs.filter((s) => s.guard.some((g) => g.action === 'block')).length, by_kind: [...kinds.values()].sort((a, b) => b.count - a.count),
      daily: [...days.entries()].sort((a, b) => a[0] - b[0]).map(([d, v]) => ({ day: iso(d).slice(0, 10), ...v })) })
  }
  if (path === '/guardrails/violations') {
    const hours = hoursParam(q, 24 * 7)
    const only = q.get('only_blocked') === 'true'
    const kind = q.get('kind')
    const xs = spans.filter((s) => s.startedMs >= NOW - hours * HOUR && s.guard.length && (!only || s.guard.some((g) => g.action === 'block')) && (!kind || s.guard.some((g) => g.kind === kind)))
    const rows: GuardrailViolationRow[] = xs.slice(0, Number(q.get('limit') ?? 50)).map((s) => ({ span_id: s.span_id, trace_id: s.trace_id, name: s.name, model: s.model,
      status: s.status, started_at: s.started_at, blocked: s.guard.some((g) => g.action === 'block'), violations: s.guard }))
    return ok({ violations: rows })
  }

  // organization, keys, billing
  if (path === '/org') return ok({ id: 'org_demo', name: 'Demo workspace', slug: 'demo', plan: 'free', plan_status: null, has_billing: false, role: 'admin', kind: 'user',
    limits: { traces_per_month: 10000, eval_runs_per_month: 50, max_projects: 3 } })
  if (path === '/org/usage') return ok({ period: new Date(NOW).toISOString().slice(0, 7), resets_at: iso(Date.UTC(new Date(NOW).getUTCFullYear(), new Date(NOW).getUTCMonth() + 1, 1)),
    plan: 'free', traces: { used: SPANS.length, limit: 10000 }, eval_runs: { used: state.runs.length, limit: 50 }, projects: { used: state.projects.length, limit: 3 } })
  if (path === '/projects' && method === 'GET') return ok(state.projects)
  if (path === '/projects' && method === 'POST') {
    if (state.projects.length >= 3) return fail(402, 'Your Free plan allows 3 projects. Upgrade to add more.')
    const name = String(body.name ?? '').trim(); const slug = String(body.slug ?? '').trim()
    if (!name || !slug) return fail(422, 'name and slug are required')
    const p: ProjectRow = { id: 'proj-' + (state.projects.length + 1), name, slug, key: slug, description: (body.description as string) ?? null, created_at: iso(Date.now()) }
    state.projects.push(p); return { status: 201, body: p }
  }
  if (path === '/org/api-keys' && method === 'GET') return ok({ keys: state.keys })
  if (path === '/org/api-keys' && method === 'POST') {
    const proj = state.projects.find((p) => p.key === body.project || p.slug === body.project) ?? state.projects[0]
    const secret = 'fobs_live_' + rid(mulberry32(Date.now() % 100000), '', 32)
    const row: ApiKeyRow = { id: 'key-' + (state.keys.length + 1), key_prefix: secret.slice(0, 14), name: String(body.name ?? 'key'), scopes: (body.scopes as string[]) ?? ['ingest'],
      last_used_at: null, expires_at: body.expires_in_days ? iso(Date.now() + Number(body.expires_in_days) * DAY) : null, revoked: false,
      created_at: iso(Date.now()), created_by: 'you (demo)', project_key: proj.key, project_name: proj.name }
    state.keys.unshift(row)
    return { status: 201, body: { ...row, key: secret, notice: 'Copy this key now. It is shown once and cannot be retrieved later. (Demo key: it does not work anywhere.)' } }
  }
  if ((m = path.match(/^\/org\/api-keys\/([^/]+)$/)) && method === 'DELETE') {
    const k = state.keys.find((x) => x.id === m![1]); if (!k) return fail(404, 'key not found')
    k.revoked = true; return ok({ revoked: true })
  }
  if (path === '/billing/checkout' || path === '/billing/portal') return fail(400, 'Billing is turned off in the demo.')

  return fail(404, `demo API has no route for ${method} ${path}`)
}
