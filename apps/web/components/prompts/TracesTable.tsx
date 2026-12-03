import type { VersionTrace } from '../../lib/api'
import { Badge, Card, colors, fmtDate, Muted } from '../ui'

export function TracesTable({ traces }: { traces: VersionTrace[] }) {
  if (traces.length === 0) return <Card><Muted>No traces have used this version yet.</Muted></Card>
  return (
    <Card style={{ padding: 0, overflowX: 'auto' }}>
      <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
        <thead>
          <tr style={{ color: colors.muted, textAlign: 'left' }}>
            {['Time', 'Model', 'Status', 'Latency', 'Cost', 'Halluc.', 'Prompt'].map((h) => (
              <th key={h} style={{ padding: '10px 12px', fontWeight: 400, borderBottom: `1px solid ${colors.border}` }}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {traces.map((t) => (
            <tr key={t.span_id}>
              <td style={td}>{fmtDate(t.started_at)}</td>
              <td style={td}>{t.model}</td>
              <td style={td}><Badge color={t.status === 'ok' ? colors.green : colors.red} title={t.error ?? undefined}>{t.status}</Badge></td>
              <td style={td}>{Math.round(t.latency_ms)} ms</td>
              <td style={td}>${Number(t.cost_usd).toFixed(5)}</td>
              <td style={{ ...td, color: t.hallucination_score === null ? colors.muted : t.hallucination_score >= 0.5 ? colors.red : colors.green }}>
                {t.hallucination_score === null ? 'pending' : t.hallucination_score.toFixed(2)}
              </td>
              <td style={{ ...td, whiteSpace: 'normal', maxWidth: 320, color: colors.muted }}>{t.prompt_preview}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Card>
  )
}

const td: React.CSSProperties = { padding: '8px 12px', borderBottom: `1px solid ${colors.border}`, whiteSpace: 'nowrap' }
