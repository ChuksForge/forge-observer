'use client'

import Link from 'next/link'
import { useState } from 'react'
import { safetyApi } from '../../lib/api'
import { useAsync } from '../../hooks/useAsync'
import { useProject } from '../../hooks/useProject'
import { StackedBars } from '../../components/charts/StackedBars'
import { Badge, Card, colors, ErrorBox, fmtDate, HOUR_OPTIONS, Loading, Muted, selectStyle, Stat } from '../../components/ui'

const ACTION_COLOR: Record<string, string> = { block: colors.red, redact: colors.yellow, flag: colors.purple }

export default function GuardrailsPage() {
  const [project] = useProject()
  const [hoursIdx, setHoursIdx] = useState(1)
  const [onlyBlocked, setOnlyBlocked] = useState(false)
  const [kind, setKind] = useState<string>('')
  const hours = HOUR_OPTIONS[hoursIdx].hours

  const summary = useAsync(project ? () => safetyApi.guardrailSummary(project, hours) : null, `gs:${project}:${hours}`)
  const list = useAsync(project ? () => safetyApi.guardrailViolations(project, hours, onlyBlocked, kind || undefined) : null,
                        `gv:${project}:${hours}:${onlyBlocked}:${kind}`)
  const s = summary.data
  const kinds = Array.from(new Set((s?.by_kind ?? []).map((k) => k.kind)))

  return (
    <main style={{ maxWidth: 1100, margin: '0 auto', padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <h1 style={{ fontSize: 22, fontWeight: 650, letterSpacing: '-0.02em', margin: 0 }}>Guardrails</h1>
        <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
          <select value={hoursIdx} onChange={(e) => setHoursIdx(Number(e.target.value))} style={selectStyle} aria-label="time window">
            {HOUR_OPTIONS.map((h, i) => <option key={h.label} value={i}>{h.label}</option>)}
          </select>
        </div>
      </div>

      {(summary.loading || !project) && <Loading />}
      {summary.error && <ErrorBox message={summary.error} onRetry={summary.reload} />}

      {s && (
        <>
          <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
            <Stat label="Blocked requests" value={s.blocked_spans.toLocaleString()} color={s.blocked_spans > 0 ? colors.red : undefined}
                  sub="never reached the model (input) or were withheld (output)" />
            <Stat label="Spans with activity" value={s.spans_with_activity.toLocaleString()}
                  sub={`of ${s.total_spans.toLocaleString()} spans in this window`} />
            <Stat label="Violation kinds" value={kinds.length} />
          </div>

          {s.spans_with_activity === 0 ? (
            <Card>
              <Muted>
                No guardrail activity recorded in this window. Violations appear here when a <code>Guard</code> runs
                inside a traced function (<code>@guard.protect</code> under <code>@forge.trace</code>).
              </Muted>
            </Card>
          ) : (
            <>
              <Card>
                <div style={{ fontSize: 13, marginBottom: 8 }}>Violations per day</div>
                <StackedBars
                  rows={s.daily.map((d) => ({ label: d.day, blocked: d.blocked, redacted: d.redacted, flagged: d.flagged }))}
                  series={[{ key: 'blocked', label: 'Blocked', color: colors.red },
                           { key: 'redacted', label: 'Redacted', color: colors.amber },
                           { key: 'flagged', label: 'Flagged', color: colors.purple }]} />
              </Card>

              <Card style={{ padding: 0, overflowX: 'auto' }}>
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
                  <thead>
                    <tr style={{ color: colors.muted, textAlign: 'left' }}>
                      {['Violation', 'Stage', 'Action', 'Count'].map((h) => (
                        <th key={h} style={{ padding: '10px 12px', fontWeight: 400, borderBottom: `1px solid ${colors.border}` }}>{h}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {s.by_kind.map((k, i) => (
                      <tr key={i} onClick={() => setKind(k.kind)} style={{ cursor: 'pointer' }} title="Filter the list below">
                        <td style={td}>{k.kind}</td>
                        <td style={td}>{k.stage}</td>
                        <td style={td}><Badge color={ACTION_COLOR[k.action] ?? colors.muted}>{k.action}</Badge></td>
                        <td style={td}>{k.count.toLocaleString()}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </Card>
            </>
          )}
        </>
      )}

      <div style={{ display: 'flex', gap: 14, alignItems: 'center', flexWrap: 'wrap' }}>
        <strong style={{ fontSize: 14 }}>Recent</strong>
        <label style={{ fontSize: 12, color: colors.muted, display: 'flex', gap: 6, alignItems: 'center' }}>
          <input type="checkbox" checked={onlyBlocked} onChange={(e) => setOnlyBlocked(e.target.checked)} /> blocked only
        </label>
        {kind && (
          <button onClick={() => setKind('')} style={{ background: 'transparent', border: `1px solid ${colors.border}`, color: colors.text,
                  borderRadius: 999, padding: '2px 10px', fontSize: 11, cursor: 'pointer', fontFamily: 'inherit' }}>
            {kind} ✕
          </button>
        )}
      </div>

      {list.loading && <Loading />}
      {list.error && <ErrorBox message={list.error} onRetry={list.reload} />}
      {list.data && list.data.violations.length === 0 && <Card><Muted>Nothing matches these filters.</Muted></Card>}
      {list.data && list.data.violations.length > 0 && (
        <Card style={{ padding: 0, overflowX: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
            <thead>
              <tr style={{ color: colors.muted, textAlign: 'left' }}>
                {['Time', 'Span', 'Model', 'Outcome', 'Violations'].map((h) => (
                  <th key={h} style={{ padding: '10px 12px', fontWeight: 400, borderBottom: `1px solid ${colors.border}` }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {list.data.violations.map((r) => (
                <tr key={r.span_id}>
                  <td style={td}>{fmtDate(r.started_at)}</td>
                  <td style={td}>{r.name}</td>
                  <td style={td}>{r.model ?? '—'}</td>
                  <td style={td}><Badge color={r.blocked ? colors.red : colors.green}>{r.blocked ? 'blocked' : 'allowed'}</Badge></td>
                  <td style={{ ...td, whiteSpace: 'normal' }}>
                    <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                      {r.violations.map((v, i) => (
                        <Badge key={i} color={ACTION_COLOR[v.action] ?? colors.muted} title={`${v.stage}${v.detail ? ' · ' + v.detail : ''}`}>{v.kind}</Badge>
                      ))}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
      )}
      <Muted>
        Only violation kinds and counts are recorded, never the text that triggered them. Injection detection is a
        heuristic tripwire, so an empty list does not prove no attempts were made. <Link href="/prompts" style={{ color: colors.muted }}>Prompts</Link>
      </Muted>
    </main>
  )
}

const td: React.CSSProperties = { padding: '10px 12px', borderBottom: `1px solid ${colors.border}`, whiteSpace: 'nowrap' }
