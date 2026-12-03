import type { EvalCase, EvalMetrics, EvalRun, EvalSuite, RegressionItem, RegressionReport } from '../../lib/api'
import { clamp, id, mulberry32 } from './rng'
import { DEMO_PROJECT, NOW } from './spans'

const HOUR = 3600e3
const QUALITY_THRESHOLD = 0.1
const LATENCY_THRESHOLD = 0.3

export const SUITES: EvalSuite[] = [
  { id: 'suite-support-qa', project_id: DEMO_PROJECT, name: 'Support QA', description: 'Refund, billing and SLA questions with reference answers.',
    dataset_path: 'data/eval_sets/sample_qa.jsonl', created_at: new Date(NOW - 13 * 24 * HOUR).toISOString() },
  { id: 'suite-doc-faithfulness', project_id: DEMO_PROJECT, name: 'Document summary faithfulness', description: 'Contract and policy excerpts; numbers must match.',
    dataset_path: 'data/eval_sets/doc_faithfulness.jsonl', created_at: new Date(NOW - 10 * 24 * HOUR).toISOString() },
]

export interface RunRecord { run: EvalRun; cases: EvalCase[] }

function mean(xs: number[]): number | null { return xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null }

export function metricsFrom(cases: EvalCase[]): EvalMetrics {
  const ok = cases.filter((c) => c.error === null)
  return {
    accuracy: round(mean(ok.map((c) => c.accuracy ?? 0)), 4), relevance: round(mean(ok.map((c) => c.relevance ?? 0)), 4),
    toxicity_rate: round(mean(ok.map((c) => c.toxicity ?? 0)), 4),
    avg_latency_ms: Math.round(mean(ok.map((c) => c.latency_ms ?? 0)) ?? 0),
    total_cost_usd: Number(cases.reduce((a, c) => a + (c.cost_usd ?? 0), 0).toFixed(6)),
    pass_rate: cases.length ? Number((cases.filter((c) => c.passed).length / cases.length).toFixed(4)) : 0,
  }
}
const round = (v: number | null, d: number) => (v === null ? null : Number(v.toFixed(d)))

export function detectRegressions(current: EvalMetrics, previous: EvalMetrics | null): RegressionItem[] {
  if (!previous) return []
  const out: RegressionItem[] = []
  for (const m of ['accuracy', 'relevance', 'pass_rate'] as const) {
    const prev = previous[m]
    const curr = current[m]
    if (prev == null || curr == null || prev === 0) continue
    const delta = (curr - prev) / prev
    if (delta < -QUALITY_THRESHOLD) out.push({ metric: m, previous: prev, current: curr, delta_pct: Number((delta * 100).toFixed(2)), severity: delta < -0.2 ? 'critical' : 'warning' })
  }
  const pl = previous.avg_latency_ms
  const cl = current.avg_latency_ms
  if (pl && cl) {
    const delta = (cl - pl) / pl
    if (delta > LATENCY_THRESHOLD) out.push({ metric: 'avg_latency_ms', previous: pl, current: cl, delta_pct: Number((delta * 100).toFixed(2)), severity: delta > 0.6 ? 'critical' : 'warning' })
  }
  return out
}

export function makeCases(runId: string, seed: number, accuracy: number, latencyBase: number, total = 24, errorCases = 0): EvalCase[] {
  const r = mulberry32(seed)
  return Array.from({ length: total }, (_, i) => {
    const err = i >= total - errorCases
    const pass = !err && r() < accuracy
    const acc = err ? null : pass ? 0.8 + r() * 0.2 : 0.1 + r() * 0.5
    return {
      id: id(r, 'ec_'), run_id: runId, case_id: `q-${String(i + 1).padStart(3, '0')}`, passed: err ? false : pass,
      latency_ms: err ? null : Math.round(latencyBase * (0.6 + r() * 0.9)), cost_usd: err ? null : Number((0.0008 + r() * 0.0012).toFixed(6)),
      accuracy: acc === null ? null : Number(acc.toFixed(3)), relevance: err ? null : Number(clamp(0.82 + r() * 0.16, 0, 1).toFixed(3)),
      toxicity: err ? null : Number((r() < 0.04 ? 0.2 + r() * 0.2 : 0).toFixed(3)),
      error: err ? 'provider 429: rate limit exceeded' : null, created_at: new Date(NOW).toISOString(),
    }
  })
}

function record(i: number, suite: EvalSuite, ageHours: number, version: string | null, accuracy: number, latency: number, errorCases = 0): RunRecord {
  const runId = `run-${suite.id.split('-')[1]}-${i}`
  const cases = makeCases(runId, 1000 + i * 17 + suite.name.length, accuracy, latency, 24, errorCases)
  const started = NOW - ageHours * HOUR
  const run: EvalRun = {
    id: runId, suite_id: suite.id, suite_name: suite.name, project_id: DEMO_PROJECT, prompt_version: version, status: 'completed',
    total_cases: cases.length, passed_cases: cases.filter((c) => c.passed).length, metrics: metricsFrom(cases), regressions: [],
    started_at: new Date(started).toISOString(), completed_at: new Date(started + 95e3).toISOString(), created_at: new Date(started).toISOString(),
  }
  return { run, cases }
}

export function buildRuns(): RunRecord[] {
  const [s1, s2] = SUITES
  const recs = [
    record(1, s1, 12 * 24, 'v1', 0.78, 900), record(2, s1, 8.5 * 24, 'v2', 0.83, 940), record(3, s1, 5 * 24, 'v3', 0.62, 1650, 1),
    record(4, s1, 3 * 24, 'v3', 0.66, 1500), record(5, s1, 30, 'v4', 0.88, 1020),
    record(6, s2, 9 * 24, 'v1', 0.71, 1300), record(7, s2, 4 * 24, 'v2', 0.79, 1280), record(8, s2, 20, 'v3', 0.86, 1210),
  ]
  for (const rec of recs) {
    const prev = recs.filter((x) => x.run.suite_id === rec.run.suite_id && x.run.status === 'completed' &&
      new Date(x.run.completed_at ?? 0) < new Date(rec.run.completed_at ?? 0)).sort((a, b) => +new Date(b.run.completed_at ?? 0) - +new Date(a.run.completed_at ?? 0))[0]
    rec.run.regressions = detectRegressions(rec.run.metrics ?? {}, prev?.run.metrics ?? null)
  }
  return recs
}

export function regressionReport(all: RunRecord[], rec: RunRecord): RegressionReport {
  const prev = all.filter((x) => x.run.suite_id === rec.run.suite_id && x.run.status === 'completed' &&
    new Date(x.run.completed_at ?? 0) < new Date(rec.run.completed_at ?? rec.run.created_at))
    .sort((a, b) => +new Date(b.run.completed_at ?? 0) - +new Date(a.run.completed_at ?? 0))[0]
  const regs = rec.run.regressions ?? []
  return {
    run_id: rec.run.id, suite_id: rec.run.suite_id, suite_name: rec.run.suite_name, status: rec.run.status, total_cases: rec.run.total_cases,
    passed_cases: rec.run.passed_cases, pass_rate: rec.run.metrics?.pass_rate ?? null, regressions: regs, has_regressions: regs.length > 0,
    current_metrics: rec.run.metrics ?? {}, previous_metrics: prev?.run.metrics ?? {}, compared_to: prev?.run.id ?? null,
  }
}
