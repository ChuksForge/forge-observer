/**
 * apps/web/lib/api.ts
 * Typed API client for the ForgeObserver dashboard API.
 */

const API_BASE = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

// Set by <AuthBridge/> when Clerk is enabled; returns a fresh session token (or null).
let tokenProvider: (() => Promise<string | null>) | null = null
export function setTokenProvider(fn: (() => Promise<string | null>) | null) { tokenProvider = fn }

// FastAPI errors carry detail as a string, { errors: string[] } (alert rules) or [{ msg, loc }] (validation).
function describeDetail(d: unknown): string {
  if (typeof d === 'string') return d
  if (d && typeof d === 'object' && !Array.isArray(d)) {
    const errs = (d as { errors?: unknown }).errors
    if (Array.isArray(errs)) return errs.map(String).join('; ')
  }
  if (Array.isArray(d)) {
    return d.map((e) => {
      const msg = (e as { msg?: unknown })?.msg
      const loc = (e as { loc?: unknown })?.loc
      const where = Array.isArray(loc) ? loc.filter((x) => x !== 'body').join('.') : ''
      return typeof msg === 'string' ? (where ? where + ': ' + msg : msg) : ''
    }).filter(Boolean).join('; ')
  }
  return ''
}

async function apiFetch<T>(path: string, options?: RequestInit): Promise<T> {
  const token = tokenProvider ? await tokenProvider() : null
  let res: Response
  try {
    res = await fetch(API_BASE + path, {
      ...options,
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: 'Bearer ' + token } : {}),
        ...options?.headers,
      },
    })
  } catch {
    throw new ApiError(0, `Cannot reach the API at ${API_BASE}. Is it running, and does NEXT_PUBLIC_API_URL point at it?`)
  }
  if (!res.ok) {
    // FastAPI errors carry { detail: string | object }
    let detail = ''
    try {
      const body = await res.json()
      detail = describeDetail(body?.detail)
    } catch { /* non-JSON error body */ }
    if (res.status === 404 && (!detail || detail === 'Not Found')) {
      // The API answers a missing route with a bare "Not Found". If its routes exist, the wrong server is answering.
      throw new ApiError(404, `${API_BASE}${path} returned 404 Not Found. If the ForgeObserver API is running, another app may be using that port, or NEXT_PUBLIC_API_URL is wrong (restart the dev server after changing it).`)
    }
    throw new ApiError(res.status, detail || `API ${res.status} ${API_BASE}${path}`)
  }
  return res.json() as Promise<T>
}

// ── Prompt versioning ──────────────────────────────

export interface PromptSummary {
  name: string; version_count: number; updated_at: string
  latest_id: string; latest_version: string
  trace_count: number; last_used: string | null
}

export interface PromptVersionRow {
  id: string; project_id: string; name: string
  version: string; version_seq: number; content_hash: string
  parent_id: string | null; parent_version?: string | null
  description: string | null; variables: string[]
  metadata: Record<string, unknown>; created_at: string
  trace_count?: number; last_used?: string | null
  content?: string
}

export type ChangeType = 'modified' | 'added' | 'removed' | 'moved' | 'cosmetic'

export interface DiffChange {
  type: ChangeType; old: string | null; new: string | null
  old_line: number | null; new_line: number | null
  similarity?: number
  word_diff?: { op: string; old: string; new: string }[]
}

export interface DiffSignal {
  kind: string; before?: unknown; after?: unknown; variable?: string; context?: string
}

export interface PromptDiff {
  name: string; from: string; to: string
  identical: boolean
  change_kind: 'identical' | 'cosmetic' | 'reordered' | 'minor' | 'moderate' | 'major'
  similarity: number
  stats: Record<string, number>
  changes: DiffChange[]; changes_truncated?: boolean
  signals: DiffSignal[]
  variables: { added: string[]; removed: string[] }
  unified: string
}

export type Verdict =
  | 'improved' | 'regressed' | 'no_significant_change'
  | 'insufficient_data' | 'not_tested' | 'no_data'

export interface CompareMetric {
  metric: string; unit: 'ratio' | 'ms' | 'usd' | 'tokens'
  base: number | null; candidate: number | null
  abs_delta: number | null; rel_delta: number | null
  n_base: number; n_candidate: number
  p_value: number | null; verdict: Verdict
}

export interface PromptCompare {
  name: string; base_id: string; candidate_id: string
  base_label: string; candidate_label: string
  base_traces: number; candidate_traces: number
  window_hours: number | null; min_samples: number; alpha: number
  overall: 'improved' | 'regressed' | 'mixed' | 'no_significant_change' | 'insufficient_data'
  summary: string[]; metrics: CompareMetric[]
}

export interface VersionTrace {
  span_id: string; trace_id: string; model: string; status: string
  latency_ms: number; cost_usd: number; total_tokens: number
  hallucination_score: number | null; started_at: string; error: string | null
  prompt_preview: string; response_preview: string
}

const q = (params: Record<string, string | number | undefined | null>) => {
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== '') sp.set(k, String(v))
  return sp.toString()
}

export const promptsApi = {
  list: (project: string) =>
    apiFetch<{ prompts: PromptSummary[] }>('/api/v1/prompts?' + q({ project_id: project })),
  versions: (project: string, name: string) =>
    apiFetch<{ name: string; versions: PromptVersionRow[] }>(
      '/api/v1/prompts/' + encodeURIComponent(name) + '/versions?' + q({ project_id: project })),
  version: (id: string) => apiFetch<PromptVersionRow>('/api/v1/prompt-versions/' + id),
  traces: (id: string, limit = 25, offset = 0) =>
    apiFetch<{ traces: VersionTrace[]; limit: number; offset: number }>(
      '/api/v1/prompt-versions/' + id + '/traces?' + q({ limit, offset })),
  diff: (project: string, name: string, from: string, to: string) =>
    apiFetch<PromptDiff>('/api/v1/prompts/' + encodeURIComponent(name) + '/diff?' +
      q({ project_id: project, from, to })),
  compare: (project: string, name: string, base: string, candidate: string,
            windowHours?: number, minSamples?: number) =>
    apiFetch<PromptCompare>('/api/v1/prompts/' + encodeURIComponent(name) + '/compare?' +
      q({ project_id: project, base, candidate, window_hours: windowHours, min_samples: minSamples })),
}

export interface SpanSummary {
  span_id: string; trace_id: string; project_id: string
  name: string; kind: string; status: string
  model: string; provider: string
  latency_ms: number; total_tokens: number; cost_usd: number
  hallucination_score: number | null; started_at: string; error: string | null
}

export interface StatCard {
  total_requests: number; avg_latency_ms: number; p95_latency_ms: number
  total_cost_usd: number; total_tokens: number
  hallucination_rate: number; error_rate: number; flagged_count: number
}

export const api = {
  traces: {
    list: (projectId: string, params?: Record<string, string | number>) => {
      const qs = new URLSearchParams({ project_id: projectId, ...(params as Record<string, string>) })
      return apiFetch<{ spans: SpanSummary[]; total: number }>('/api/v1/traces?' + qs)
    },
    get: (spanId: string) => apiFetch<SpanSummary>('/api/v1/traces/' + spanId),
  },
  analytics: {
    overview:   (p: string, h = 24) => apiFetch<StatCard>('/api/v1/analytics/overview?project_id=' + p + '&hours=' + h),
    timeseries: (p: string, h = 24) => apiFetch<unknown[]>('/api/v1/analytics/timeseries?project_id=' + p + '&hours=' + h),
    models:     (p: string, h = 24) => apiFetch<unknown[]>('/api/v1/analytics/models?project_id=' + p + '&hours=' + h),
    cost:       (p: string)         => apiFetch<unknown[]>('/api/v1/analytics/cost?project_id=' + p),
  },
  projects: {
    list: () => apiFetch<unknown[]>('/api/v1/projects'),
    get:  (slug: string) => apiFetch<unknown>('/api/v1/projects/' + slug),
  },
  health: () => apiFetch<{ status: string }>('/health'),
}

// ── Cache and guardrails ───────────────────────────

export interface CacheOverview {
  project_id: string; hours: number
  hits: number; misses: number; exact_hits: number; lookups: number
  hit_rate: number | null; saved_usd: number
  daily: { day: string; hits: number; misses: number; saved_usd: number }[]
}

export interface CacheStoreStats {
  project_id: string; model: string | null
  entries: number; hits: number; saved_usd: number; entries_with_hits: number
}

export interface GuardrailSummary {
  project_id: string; hours: number
  total_spans: number; spans_with_activity: number; blocked_spans: number
  by_kind: { kind: string; stage: string; action: string; count: number }[]
  daily: { day: string; blocked: number; redacted: number; flagged: number }[]
}

export interface GuardrailViolationRow {
  span_id: string; trace_id: string; name: string; model: string | null
  status: string; started_at: string; blocked: boolean
  violations: { kind: string; action: string; stage: string; detail: string }[]
}

export const safetyApi = {
  cacheOverview: (project: string, hours: number) =>
    apiFetch<CacheOverview>('/api/v1/cache/overview?' + q({ project_id: project, hours })),
  cacheStore: (project: string, model?: string) =>
    apiFetch<CacheStoreStats>('/api/v1/cache/stats?' + q({ project_id: project, model })),
  cachePurge: (project: string, model?: string) =>
    apiFetch<{ deleted: number }>('/api/v1/cache?' + q({ project_id: project, model }), { method: 'DELETE' }),
  guardrailSummary: (project: string, hours: number) =>
    apiFetch<GuardrailSummary>('/api/v1/guardrails/summary?' + q({ project_id: project, hours })),
  guardrailViolations: (project: string, hours: number, onlyBlocked: boolean, kind?: string, limit = 50) =>
    apiFetch<{ violations: GuardrailViolationRow[] }>('/api/v1/guardrails/violations?' +
      q({ project_id: project, hours, only_blocked: onlyBlocked ? 'true' : undefined, kind, limit })),
}

// ── Organization, keys, usage, billing ─────────────

export interface Org {
  id: string; name: string; slug: string; plan: string; plan_status: string | null
  has_billing: boolean; role: 'admin' | 'member'; kind: string
  limits: { traces_per_month: number | null; eval_runs_per_month: number | null; max_projects: number | null }
}

export interface UsageMetric { used: number; limit: number | null }
export interface Usage {
  period: string; resets_at: string; plan: string
  traces: UsageMetric; eval_runs: UsageMetric; projects: UsageMetric
}

export interface ProjectRow { id: string; name: string; slug: string; key: string; description: string | null; created_at: string }

export interface ApiKeyRow {
  id: string; key_prefix: string; name: string; scopes: string[]
  last_used_at: string | null; expires_at: string | null; revoked: boolean
  created_at: string; created_by: string | null; project_key: string; project_name: string
}
export interface CreatedApiKey extends ApiKeyRow { key: string; notice: string }

export const orgApi = {
  org: () => apiFetch<Org>('/api/v1/org'),
  usage: () => apiFetch<Usage>('/api/v1/org/usage'),
  projects: () => apiFetch<ProjectRow[]>('/api/v1/projects'),
  createProject: (name: string, slug: string, description?: string) =>
    apiFetch<ProjectRow>('/api/v1/projects', { method: 'POST', body: JSON.stringify({ name, slug, description: description || null }) }),
  keys: (project?: string) =>
    apiFetch<{ keys: ApiKeyRow[] }>('/api/v1/org/api-keys?' + q({ project })),
  createKey: (project: string, name: string, scopes: string[], expiresInDays?: number) =>
    apiFetch<CreatedApiKey>('/api/v1/org/api-keys', { method: 'POST',
      body: JSON.stringify({ project, name, scopes, expires_in_days: expiresInDays ?? null }) }),
  revokeKey: (id: string) => apiFetch<{ revoked: boolean }>('/api/v1/org/api-keys/' + id, { method: 'DELETE' }),
  checkout: (plan: 'pro') =>
    apiFetch<{ url: string }>('/api/v1/billing/checkout', { method: 'POST', body: JSON.stringify({ plan }) }),
  portal: () => apiFetch<{ url: string }>('/api/v1/billing/portal', { method: 'POST' }),
}

// ── Overview analytics ─────────────────────────────

export interface TimeSeriesPoint {
  bucket: string; request_count: number; avg_latency_ms: number | null
  total_cost_usd: number; hallucination_rate: number | null; error_rate: number | null
}
export interface ModelBreakdown {
  model: string; request_count: number; total_cost_usd: number
  avg_latency_ms: number; hallucination_rate: number | null; total_tokens: number
}
export interface TrendMetric {
  metric: string; current: number; previous: number; delta: number; pct_change: number
  direction: 'up' | 'down' | 'flat'
}
export interface DashboardSummary {
  overview: StatCard; trends: Record<string, TrendMetric>
  timeseries: TimeSeriesPoint[]; models: ModelBreakdown[]; as_of: string
}
export interface CostByDay { day: string; total_cost_usd: number | null; request_count: number; total_tokens: number | null }
export interface CostByModel {
  model: string; provider: string; request_count: number; total_cost_usd: number | null
  total_input_tokens: number | null; total_output_tokens: number | null
}
export interface LatencyBucket { bucket: string; count: number }

// The analytics endpoints accept at most 168 hours (7 days); the cost endpoint has no upper bound.
export const analyticsApi = {
  summary: (project: string, hours: number) =>
    apiFetch<DashboardSummary>('/api/v1/analytics/summary?' + q({ project_id: project, hours })),
  histogram: (project: string, hours: number) =>
    apiFetch<LatencyBucket[]>('/api/v1/analytics/latency/histogram?' + q({ project_id: project, hours })),
  costByDay: (project: string, hours: number) =>
    apiFetch<CostByDay[]>('/api/v1/analytics/cost?' + q({ project_id: project, hours, group_by: 'day' })),
  costByModel: (project: string, hours: number) =>
    apiFetch<CostByModel[]>('/api/v1/analytics/cost?' + q({ project_id: project, hours, group_by: 'model' })),
}

// ── Traces ───────────────────────────────────

export interface TraceRow extends SpanSummary { prompt_version: string | null }
export interface TraceList { spans: TraceRow[]; total: number; page: number; page_size: number }
export interface TraceDetail extends TraceRow {
  prompt: string; response: string; system_prompt: string | null
  input_tokens: number; output_tokens: number
  cache_read_tokens: number | null; cache_write_tokens: number | null
  metadata: Record<string, unknown>; relevance_score: number | null; ended_at: string | null
}
export interface HallucinationDetail {
  span_id: string; score: number | null; severity: string | null; reasoning: string | null
  flagged_claims: string[]; detector_scores: Record<string, unknown>
  detectors_run: number; total_latency_ms?: number | null; error?: string | null; scored_at: string | null
}
export interface TraceSpanNode {
  span_id: string; parent_span_id: string | null; name: string; kind: string; status: string
  latency_ms: number; started_at: string; ended_at: string | null; error: string | null
}
export interface TraceFilters {
  status?: string; model?: string; search?: string; hours: number; page: number; pageSize: number
}

export const tracesApi = {
  list: (project: string, f: TraceFilters) =>
    apiFetch<TraceList>('/api/v1/traces?' + q({
      project_id: project, status: f.status, model: f.model, search: f.search,
      hours: f.hours, page: f.page, page_size: f.pageSize })),
  get: (spanId: string) => apiFetch<TraceDetail>('/api/v1/traces/' + encodeURIComponent(spanId)),
  spans: (traceId: string) =>
    apiFetch<{ trace_id: string; spans: TraceSpanNode[] }>('/api/v1/traces/' + encodeURIComponent(traceId) + '/spans'),
  hallucination: (spanId: string) =>
    apiFetch<HallucinationDetail>('/api/v1/traces/' + encodeURIComponent(spanId) + '/hallucination'),
  rescore: (spanId: string) =>
    apiFetch<{ status: string; span_id: string; task_id: string }>(
      '/api/v1/traces/' + encodeURIComponent(spanId) + '/rescore', { method: 'POST' }),
}

// ── Evaluations ────────────────────────────────────

export interface EvalSuite {
  id: string; project_id: string; name: string; description: string | null
  dataset_path: string | null; created_at: string
}
export interface EvalMetrics {
  accuracy?: number | null; relevance?: number | null; toxicity_rate?: number | null
  avg_latency_ms?: number | null; total_cost_usd?: number | null; pass_rate?: number | null
  [key: string]: number | null | undefined
}
export interface RegressionItem {
  metric: string; previous: number; current: number; delta_pct: number; severity: 'warning' | 'critical' | string
}
export interface EvalRun {
  id: string; suite_id: string; suite_name: string | null; project_id: string
  prompt_version: string | null; status: string; total_cases: number; passed_cases: number | null
  metrics: EvalMetrics | null; regressions: RegressionItem[] | null
  started_at: string | null; completed_at: string | null; created_at: string
}
export interface EvalCase {
  id: string; run_id: string; case_id: string; passed: boolean | null; latency_ms: number | null
  cost_usd: number | null; accuracy: number | null; relevance: number | null
  toxicity: number | null; error: string | null; created_at: string
}
export interface RegressionReport {
  run_id: string; suite_id: string; suite_name: string | null; status: string
  total_cases: number; passed_cases: number | null; pass_rate: number | null
  regressions: RegressionItem[]; has_regressions: boolean
  current_metrics: EvalMetrics; previous_metrics: EvalMetrics; compared_to: string | null
}
export interface RunRequest {
  suite_id: string; project_id: string; model?: string; prompt_version?: string; system_prompt?: string
}

export const evalsApi = {
  suites: (project: string) => apiFetch<EvalSuite[]>('/api/v1/evals/suites?' + q({ project_id: project })),
  createSuite: (project: string, name: string, description?: string, datasetPath?: string) =>
    apiFetch<EvalSuite>('/api/v1/evals/suites', { method: 'POST',
      body: JSON.stringify({ project_id: project, name, description: description || null, dataset_path: datasetPath || null }) }),
  runs: (project: string, suiteId?: string, limit = 25) =>
    apiFetch<EvalRun[]>('/api/v1/evals/runs?' + q({ project_id: project, suite_id: suiteId, limit })),
  run: (id: string) => apiFetch<EvalRun>('/api/v1/evals/runs/' + encodeURIComponent(id)),
  cases: (id: string) =>
    apiFetch<{ run_id: string; cases: EvalCase[]; total: number }>('/api/v1/evals/runs/' + encodeURIComponent(id) + '/cases'),
  regression: (id: string) =>
    apiFetch<RegressionReport>('/api/v1/evals/runs/' + encodeURIComponent(id) + '/regression'),
  trigger: (req: RunRequest) =>
    apiFetch<{ status: string; task_id?: string; message?: string; run_id?: string }>(
      '/api/v1/evals/runs', { method: 'POST', body: JSON.stringify(req) }),
}

// ── Alerts ─────────────────────────────────────────

export type AlertChannel = 'slack' | 'email' | 'webhook'
export type AlertSeverity = 'info' | 'warning' | 'critical'
export interface AlertMetric {
  name: string; label: string; description: string; unit: string; source: string
  supports_relative: boolean; min_samples_applies: boolean
}
export interface AlertRule {
  id: string; project_id: string; name: string; metric: string; operator: string; threshold: number
  window_secs: number; mode: 'absolute' | 'relative_change'; severity: AlertSeverity
  min_samples: number; cooldown_secs: number; notify_on_resolve: boolean
  channel: AlertChannel; channel_target: Record<string, unknown>; active: boolean
  created_at: string; updated_at: string
}
export interface AlertIncident {
  id: string; rule_id: string; rule_name: string | null; project_id: string
  metric: string | null; operator: string | null; mode: string; severity: AlertSeverity
  metric_value: number | null; peak_value: number | null; last_value: number | null; threshold: number | null
  fired_at: string; resolved_at: string | null; resolved_by: string | null; last_evaluated_at: string | null
  notification_sent: boolean; notification_attempts: number; notification_error: string | null
  resolve_notified: boolean
}
export interface RuleInput {
  project_id: string; name: string; metric: string; operator: string; threshold: number
  window_secs: number; mode: string; severity: string; min_samples: number; cooldown_secs: number
  notify_on_resolve: boolean; channel: string; channel_config: Record<string, unknown>
}
export type RulePatchInput = Partial<Omit<RuleInput, 'project_id'>>

export const alertsApi = {
  metrics: () => apiFetch<AlertMetric[]>('/api/v1/alerts/metrics'),
  rules: (project: string) => apiFetch<AlertRule[]>('/api/v1/alerts/rules?' + q({ project_id: project })),
  createRule: (input: RuleInput) =>
    apiFetch<AlertRule>('/api/v1/alerts/rules', { method: 'POST', body: JSON.stringify(input) }),
  updateRule: (id: string, patch: RulePatchInput) =>
    apiFetch<AlertRule>('/api/v1/alerts/rules/' + encodeURIComponent(id), { method: 'PATCH', body: JSON.stringify(patch) }),
  toggleRule: (id: string) =>
    apiFetch<AlertRule>('/api/v1/alerts/rules/' + encodeURIComponent(id) + '/toggle', { method: 'PATCH' }),
  deleteRule: async (id: string): Promise<void> => {
    // 204 has no body, so apiFetch (which parses JSON) is not used.
    const token = tokenProvider ? await tokenProvider() : null
    const res = await fetch(API_BASE + '/api/v1/alerts/rules/' + encodeURIComponent(id), {
      method: 'DELETE', headers: token ? { Authorization: 'Bearer ' + token } : {} })
    if (!res.ok) throw new ApiError(res.status, 'Delete failed (' + res.status + ')')
  },
  testRule: (id: string) =>
    apiFetch<{ ok: boolean; detail: string; status_code: number | null }>(
      '/api/v1/alerts/rules/' + encodeURIComponent(id) + '/test', { method: 'POST' }),
  incidents: (project: string, status: 'open' | 'resolved' | 'all') =>
    apiFetch<AlertIncident[]>('/api/v1/alerts/incidents?' + q({ project_id: project, status })),
  resolveIncident: (id: string) =>
    apiFetch<AlertIncident>('/api/v1/alerts/incidents/' + encodeURIComponent(id) + '/resolve', { method: 'POST' }),
  evaluate: (project: string, dryRun: boolean) =>
    apiFetch<Record<string, unknown>>('/api/v1/alerts/evaluate?' + q({ project_id: project, dry_run: dryRun ? 'true' : 'false' }),
      { method: 'POST' }),
}
