import type { RegressionItem } from '../../lib/api'
import { Badge, colors, fmtMs, fmtPct, fmtUsd, SEVERITY_COLOR } from '../ui'

export const RUN_STATUS_COLOR: Record<string, string> = {
  completed: colors.green, running: colors.yellow, failed: colors.red,
}

export function StatusBadge({ status }: { status: string }) {
  return <Badge color={RUN_STATUS_COLOR[status] ?? colors.muted}>{status}</Badge>
}

export function SeverityBadge({ severity }: { severity: string }) {
  return <Badge color={SEVERITY_COLOR[severity] ?? colors.muted}>{severity}</Badge>
}

/** Format a metric value by name: ratios as %, latency as ms, cost as USD. */
export function fmtMetric(name: string, v: number | null | undefined): string {
  if (v === null || v === undefined) return '—'
  if (name === 'avg_latency_ms') return fmtMs(v)
  if (name === 'total_cost_usd') return fmtUsd(v)
  return fmtPct(v)
}

export const METRIC_LABELS: Record<string, string> = {
  pass_rate: 'Pass rate', accuracy: 'Accuracy', relevance: 'Relevance',
  toxicity_rate: 'Toxicity rate', avg_latency_ms: 'Avg latency', total_cost_usd: 'Total cost',
}

export function describeRegression(r: RegressionItem): string {
  const label = METRIC_LABELS[r.metric] ?? r.metric
  return `${label}: ${fmtMetric(r.metric, r.previous)} → ${fmtMetric(r.metric, r.current)} (${r.delta_pct >= 0 ? '+' : ''}${r.delta_pct.toFixed(1)}%)`
}
