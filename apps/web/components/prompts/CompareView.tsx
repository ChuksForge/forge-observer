import type { CompareMetric, PromptCompare, Verdict } from '../../lib/api'
import { Badge, Card, colors, Muted } from '../ui'

const LABEL: Record<string, string> = {
  hallucination_rate: 'Hallucination rate', error_rate: 'Error rate', avg_latency_ms: 'Avg latency',
  avg_cost_usd: 'Avg cost / call', p50_latency_ms: 'p50 latency', p95_latency_ms: 'p95 latency',
  avg_tokens: 'Avg tokens',
}
const VERDICT: Record<Verdict, { text: string; color: string }> = {
  improved: { text: 'improved', color: colors.green },
  regressed: { text: 'regressed', color: colors.red },
  no_significant_change: { text: 'no significant change', color: colors.muted },
  insufficient_data: { text: 'not enough data', color: colors.yellow },
  not_tested: { text: 'delta only', color: colors.muted },
  no_data: { text: 'no data', color: colors.muted },
}
const OVERALL_COLOR: Record<string, string> = {
  improved: colors.green, regressed: colors.red, mixed: colors.yellow,
  no_significant_change: colors.muted, insufficient_data: colors.yellow,
}

export function fmtValue(v: number | null, unit: CompareMetric['unit']): string {
  if (v === null || v === undefined) return '—'
  switch (unit) {
    case 'ratio': return (v * 100).toFixed(1) + '%'
    case 'ms': return v >= 1000 ? (v / 1000).toFixed(2) + ' s' : Math.round(v) + ' ms'
    case 'usd': return '$' + v.toFixed(v < 0.01 ? 5 : 4)
    case 'tokens': return Math.round(v).toLocaleString()
  }
}

export function fmtDelta(m: CompareMetric): string {
  if (m.abs_delta === null) return '—'
  const sign = m.abs_delta > 0 ? '+' : m.abs_delta < 0 ? '−' : ''
  const abs = fmtValue(Math.abs(m.abs_delta), m.unit === 'ratio' ? 'ratio' : m.unit)
  const rel = m.rel_delta === null ? '' : ` (${m.rel_delta > 0 ? '+' : m.rel_delta < 0 ? '−' : ''}${Math.abs(m.rel_delta * 100).toFixed(1)}%)`
  return sign + abs + rel
}

export function CompareView({ result }: { result: PromptCompare }) {
  const thin = result.overall === 'insufficient_data'
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <Card>
        <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
          <strong style={{ fontSize: 13 }}>{result.candidate_label} vs {result.base_label}</strong>
          <Badge color={OVERALL_COLOR[result.overall] ?? colors.muted}>{result.overall.replace(/_/g, ' ')}</Badge>
          <Muted>{result.candidate_traces.toLocaleString()} vs {result.base_traces.toLocaleString()} traces</Muted>
          <Muted>{result.window_hours ? `last ${result.window_hours}h` : 'all time'}</Muted>
        </div>
        <ul style={{ margin: '10px 0 0', paddingLeft: 18, fontSize: 13, lineHeight: 1.7 }}>
          {result.summary.map((s, i) => <li key={i}>{s}</li>)}
        </ul>
        {thin && (
          <div style={{ marginTop: 8, fontSize: 12, color: colors.yellow }}>
            At least {result.min_samples} traces are needed on each side before differences are reported.
          </div>
        )}
      </Card>

      <Card style={{ padding: 0, overflowX: 'auto' }}>
        <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
          <thead>
            <tr style={{ color: colors.muted, textAlign: 'left' }}>
              {['Metric', result.base_label, result.candidate_label, 'Change', 'p-value', 'Verdict'].map((h) => (
                <th key={h} style={{ padding: '9px 10px', fontWeight: 500, borderBottom: `1px solid ${colors.border}` }}>{h}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {result.metrics.map((m) => {
              const v = VERDICT[m.verdict]
              return (
                <tr key={m.metric}>
                  <td style={td}>{LABEL[m.metric] ?? m.metric}</td>
                  <td style={td}>{fmtValue(m.base, m.unit)}</td>
                  <td style={td}>{fmtValue(m.candidate, m.unit)}</td>
                  <td style={{ ...td, color: m.verdict === 'improved' ? colors.green : m.verdict === 'regressed' ? colors.red : colors.text }}>
                    {fmtDelta(m)}
                  </td>
                  <td style={{ ...td, color: colors.muted }}>{m.p_value === null ? '—' : m.p_value < 0.001 ? '<0.001' : m.p_value.toFixed(3)}</td>
                  <td style={td}><Badge color={v.color}>{v.text}</Badge></td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </Card>
      <Muted>
        Traces are not randomised between versions, so a difference can reflect when each version ran rather than the prompt itself.
        Lower is better for every metric shown.
      </Muted>
    </div>
  )
}

const td: React.CSSProperties = { padding: '9px 10px', borderBottom: `1px solid ${colors.border}`, whiteSpace: 'nowrap' }
