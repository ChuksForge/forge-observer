import type { TrendMetric } from '../lib/api'
import { colors, Muted } from './ui'

/** `bad` says which direction is harmful: cost, latency and hallucination rate are bad when up. */
export function TrendBadge({ trend, bad }: { trend: TrendMetric | undefined; bad: 'up' | 'down' | 'none' }) {
  if (!trend) return null
  if (trend.direction === 'flat' || !Number.isFinite(trend.pct_change)) return <Muted>no change vs previous period</Muted>
  const harmful = bad !== 'none' && trend.direction === bad
  const good = bad !== 'none' && !harmful
  const color = harmful ? colors.red : good ? colors.green : colors.muted
  const arrow = trend.direction === 'up' ? '▲' : '▼'
  return (
    <span style={{ color, fontSize: 11 }}>
      {arrow} {Math.abs(trend.pct_change).toFixed(1)}% <Muted>vs previous period</Muted>
    </span>
  )
}
