'use client'

import { useState } from 'react'
import { analyticsApi } from '../lib/api'
import { useAsync } from '../hooks/useAsync'
import { useProject } from '../hooks/useProject'
import { LineChart } from '../components/charts/LineChart'
import { HBars } from '../components/charts/HBars'
import { StackedBars } from '../components/charts/StackedBars'
import { TrendBadge } from '../components/TrendBadge'
import {
  ANALYTICS_WINDOWS, Card, colors, ErrorBox, fmtMs, fmtNum, fmtPct, fmtUsd, Loading, Muted, selectStyle, Stat,
} from '../components/ui'

function bucketLabel(iso: string, hours: number): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const hh = String(d.getHours()).padStart(2, '0') + ':00'
  return hours <= 24 ? hh : `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${hh}`
}

export default function OverviewPage() {
  const [project] = useProject()
  const [winIdx, setWinIdx] = useState(2)
  const hours = ANALYTICS_WINDOWS[winIdx].hours

  const summary = useAsync(project ? () => analyticsApi.summary(project, hours) : null, `sum:${project}:${hours}`)
  const hist = useAsync(project ? () => analyticsApi.histogram(project, hours) : null, `hist:${project}:${hours}`)
  const costDay = useAsync(project ? () => analyticsApi.costByDay(project, Math.max(hours, 24 * 7)) : null, `cd:${project}:${hours}`)
  const costModel = useAsync(project ? () => analyticsApi.costByModel(project, hours) : null, `cm:${project}:${hours}`)

  const s = summary.data
  const o = s?.overview
  const empty = !!o && o.total_requests === 0

  return (
    <main style={{ maxWidth: 1100, margin: '0 auto', padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <h1 style={{ fontSize: 22, fontWeight: 650, letterSpacing: '-0.02em', margin: 0 }}>Overview</h1>
        <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
          <select value={winIdx} onChange={(e) => setWinIdx(Number(e.target.value))} style={selectStyle} aria-label="time window">
            {ANALYTICS_WINDOWS.map((w, i) => <option key={w.label} value={i}>{w.label}</option>)}
          </select>
        </div>
      </div>

      {(summary.loading || !project) && <Loading />}
      {summary.error && <ErrorBox message={summary.error} onRetry={summary.reload} />}

      {empty && (
        <Card>
          <Muted>
            No requests were traced for project “{project}” in this window. Send traces with the SDK
            (<code>@forge.trace</code>) or widen the window.
          </Muted>
        </Card>
      )}

      {s && o && !empty && (
        <>
          <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
            <Stat label="Requests" value={fmtNum(o.total_requests)} sub={<TrendBadge trend={s.trends.request_count} bad="none" />} />
            <Stat label="Avg latency" value={fmtMs(o.avg_latency_ms)} sub={<TrendBadge trend={s.trends.avg_latency_ms} bad="up" />} />
            <Stat label="p95 latency" value={fmtMs(o.p95_latency_ms)} />
            <Stat label="Cost" value={fmtUsd(o.total_cost_usd)} sub={<TrendBadge trend={s.trends.total_cost_usd} bad="up" />} />
          </div>
          <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
            <Stat label="Error rate" value={fmtPct(o.error_rate)} color={o.error_rate >= 0.05 ? colors.red : undefined} />
            <Stat label="Hallucination rate" value={fmtPct(o.hallucination_rate)}
                  sub={<TrendBadge trend={s.trends.hallucination_rate} bad="up" />}
                  color={o.hallucination_rate >= 0.1 ? colors.yellow : undefined} />
            <Stat label="Flagged responses" value={fmtNum(o.flagged_count)} sub="hallucination score 0.7 or higher" />
            <Stat label="Tokens" value={fmtNum(o.total_tokens)} />
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(420px, 1fr))', gap: 12 }}>
            <Card>
              <div style={{ fontSize: 13, marginBottom: 8 }}>Requests per hour</div>
              <LineChart ariaLabel="Requests per hour" color={colors.green}
                points={s.timeseries.map((t) => ({ label: bucketLabel(t.bucket, hours), value: t.request_count }))}
                format={(v) => v.toLocaleString()} />
            </Card>
            <Card>
              <div style={{ fontSize: 13, marginBottom: 8 }}>Average latency per hour</div>
              <LineChart ariaLabel="Average latency per hour" color={colors.purple}
                points={s.timeseries.map((t) => ({ label: bucketLabel(t.bucket, hours), value: t.avg_latency_ms }))}
                format={fmtMs} />
            </Card>
          </div>
        </>
      )}

      {!empty && (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(420px, 1fr))', gap: 12 }}>
          <Card>
            <div style={{ fontSize: 13, marginBottom: 8 }}>Latency distribution</div>
            {hist.loading && <Loading />}
            {hist.error && <ErrorBox message={hist.error} onRetry={hist.reload} />}
            {hist.data && (hist.data.length === 0 ? <Muted>No data in this window.</Muted>
              : <HBars rows={hist.data.map((b) => ({ label: b.bucket, value: b.count }))} format={(v) => v.toLocaleString()} />)}
          </Card>
          <Card>
            <div style={{ fontSize: 13, marginBottom: 8 }}>Cost by day <Muted>(at least the last 7 days)</Muted></div>
            {costDay.loading && <Loading />}
            {costDay.error && <ErrorBox message={costDay.error} onRetry={costDay.reload} />}
            {costDay.data && (costDay.data.length === 0 ? <Muted>No data in this window.</Muted>
              : <StackedBars rows={costDay.data.map((d) => ({ label: d.day.slice(0, 10), cost: Number(d.total_cost_usd ?? 0) }))}
                             series={[{ key: 'cost', label: 'Cost (USD)', color: colors.amber }]} />)}
          </Card>
        </div>
      )}

      {!empty && (
        <Card>
          <div style={{ fontSize: 13, marginBottom: 8 }}>Cost by model</div>
          {costModel.loading && <Loading />}
          {costModel.error && <ErrorBox message={costModel.error} onRetry={costModel.reload} />}
          {costModel.data && (costModel.data.length === 0 ? <Muted>No data in this window.</Muted>
            : <HBars color={colors.amber} format={fmtUsd}
                rows={costModel.data.map((m) => ({
                  label: m.model || 'unknown', value: Number(m.total_cost_usd ?? 0), sub: `${m.request_count.toLocaleString()} req` }))} />)}
        </Card>
      )}

      {s && s.models.length > 0 && !empty && (
        <Card style={{ padding: 0, overflowX: 'auto' }}>
          <div style={{ fontSize: 13, padding: '12px 16px 4px' }}>Model performance</div>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
            <thead>
              <tr style={{ color: colors.muted, textAlign: 'left' }}>
                {['Model', 'Requests', 'Avg latency', 'Cost', 'Tokens', 'Halluc. rate'].map((h) => (
                  <th key={h} style={{ padding: '10px 12px', fontWeight: 400, borderBottom: `1px solid ${colors.border}` }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {s.models.map((m) => (
                <tr key={m.model}>
                  <td style={td}>{m.model}</td><td style={td}>{fmtNum(m.request_count)}</td>
                  <td style={td}>{fmtMs(m.avg_latency_ms)}</td><td style={td}>{fmtUsd(m.total_cost_usd)}</td>
                  <td style={td}>{fmtNum(m.total_tokens)}</td><td style={td}>{fmtPct(m.hallucination_rate)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
      )}

      {s && (
        <Muted>
          Trend arrows compare with the previous period of the same length and read hourly rollups, so they can lag by a few minutes.
          Updated {new Date(s.as_of).toLocaleTimeString()}.
        </Muted>
      )}
    </main>
  )
}

const td: React.CSSProperties = { padding: '8px 12px', borderBottom: `1px solid ${colors.border}`, whiteSpace: 'nowrap' }
