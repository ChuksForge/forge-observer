'use client'

import { useState } from 'react'
import { alertsApi, type AlertRule, type RuleInput, type RulePatchInput } from '../../lib/api'
import { useAsync } from '../../hooks/useAsync'
import { useProject } from '../../hooks/useProject'
import { RuleForm } from '../../components/alerts/RuleForm'
import { SeverityBadge } from '../../components/evals/bits'
import { Badge, Btn, Card, colors, ErrorBox, fmtDate, Loading, Muted, Pre, selectStyle, Tabs } from '../../components/ui'

type Tab = 'incidents' | 'rules'
const OP: Record<string, string> = { gt: '>', gte: '≥', lt: '<', lte: '≤', eq: '=' }

function num(v: number | null | undefined): string {
  return v === null || v === undefined ? '—' : Number(v).toLocaleString(undefined, { maximumFractionDigits: 4 })
}

function targetText(r: AlertRule): string {
  const t = r.channel_target ?? {}
  const parts = Object.values(t).map((v) => (Array.isArray(v) ? v.join(', ') : String(v)))
  return parts.length ? parts.join(' · ') : 'server default'
}

export default function AlertsPage() {
  const [project] = useProject()
  const [tab, setTab] = useState<Tab>('incidents')
  const [status, setStatus] = useState<'open' | 'resolved' | 'all'>('open')
  const [editing, setEditing] = useState<AlertRule | 'new' | null>(null)
  const [note, setNote] = useState<{ text: string; error: boolean } | null>(null)
  const [report, setReport] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)

  const metrics = useAsync(() => alertsApi.metrics(), 'am')
  const rules = useAsync(project ? () => alertsApi.rules(project) : null, `ar:${project}`)
  const incidents = useAsync(project ? () => alertsApi.incidents(project, status) : null, `ai:${project}:${status}`)

  async function act(id: string, fn: () => Promise<string | void>) {
    setBusy(id); setNote(null)
    try {
      const msg = await fn()
      if (msg) setNote({ text: msg, error: false })
    } catch (e) { setNote({ text: e instanceof Error ? e.message : 'Action failed', error: true }) }
    finally { setBusy(null) }
  }

  async function save(input: RuleInput | RulePatchInput) {
    if (editing === 'new') await alertsApi.createRule(input as RuleInput)
    else if (editing) await alertsApi.updateRule(editing.id, input as RulePatchInput)
    setEditing(null); rules.reload()
  }

  async function evaluate() {
    if (!project) return
    setBusy('eval'); setNote(null); setReport(null)
    try { setReport(JSON.stringify(await alertsApi.evaluate(project, true), null, 2)) }
    catch (e) { setNote({ text: e instanceof Error ? e.message : 'Evaluation failed', error: true }) }
    finally { setBusy(null) }
  }

  const ruleList = rules.data ?? []
  const openCount = tab === 'incidents' && status === 'open' ? incidents.data?.length : undefined

  return (
    <main style={{ maxWidth: 1100, margin: '0 auto', padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <h1 style={{ fontSize: 22, fontWeight: 650, letterSpacing: '-0.02em', margin: 0 }}>Alerts</h1>
      </div>

      <Tabs<Tab> tabs={[{ id: 'incidents', label: 'Incidents' }, { id: 'rules', label: `Rules${rules.data ? ` (${ruleList.length})` : ''}` }]}
                 value={tab} onChange={setTab} />

      {note && (note.error ? <ErrorBox message={note.text} /> : <div style={{ fontSize: 12, color: colors.muted }}>{note.text}</div>)}

      {tab === 'incidents' && (
        <>
          <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
            <select value={status} onChange={(e) => setStatus(e.target.value as typeof status)} style={selectStyle} aria-label="incident status">
              <option value="open">Open</option><option value="resolved">Resolved</option><option value="all">All</option>
            </select>
            <Btn onClick={evaluate} disabled={busy === 'eval'} title="Shows what would fire right now. Nothing is changed or sent.">
              {busy === 'eval' ? 'Evaluating…' : 'Check rules now (dry run)'}
            </Btn>
            {openCount !== undefined && <Muted>{openCount} open</Muted>}
          </div>
          {report && <Pre maxHeight={260}>{report}</Pre>}
          {incidents.loading && !incidents.data && <Loading />}
          {incidents.error && <ErrorBox message={incidents.error} onRetry={incidents.reload} />}
          {incidents.data && incidents.data.length === 0 && (
            <Card><Muted>{status === 'open' ? 'No open incidents.' : 'No incidents found.'}</Muted></Card>
          )}
          {incidents.data && incidents.data.length > 0 && (
            <Card style={{ padding: 0, overflowX: 'auto' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
                <thead>
                  <tr style={{ color: colors.muted, textAlign: 'left' }}>
                    {['Severity', 'Rule', 'Value', 'Peak', 'Threshold', 'Fired', 'Resolved', 'Notification', ''].map((h) => (
                      <th key={h} style={{ padding: '10px 12px', fontWeight: 400, borderBottom: `1px solid ${colors.border}` }}>{h}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {incidents.data.map((i) => (
                    <tr key={i.id}>
                      <td style={td}><SeverityBadge severity={i.severity} /></td>
                      <td style={td} title={i.metric ?? undefined}>{i.rule_name ?? i.rule_id}</td>
                      <td style={td}>{num(i.last_value ?? i.metric_value)}</td>
                      <td style={td}>{num(i.peak_value)}</td>
                      <td style={td}>{i.operator ? OP[i.operator] ?? i.operator : ''} {num(i.threshold)}{i.mode === 'relative_change' ? '%' : ''}</td>
                      <td style={td}>{fmtDate(i.fired_at)}</td>
                      <td style={td}>{i.resolved_at ? <>{fmtDate(i.resolved_at)} <Muted>{i.resolved_by ?? ''}</Muted></> : <Badge color={colors.red}>open</Badge>}</td>
                      <td style={td}>
                        {i.notification_sent ? <Badge color={colors.green}>sent</Badge>
                          : i.notification_error ? <Badge color={colors.red} title={i.notification_error}>failed ({i.notification_attempts})</Badge>
                          : <Badge color={colors.muted}>pending</Badge>}
                      </td>
                      <td style={td}>
                        {!i.resolved_at && (
                          <Btn disabled={busy === i.id}
                               onClick={() => act(i.id, async () => { await alertsApi.resolveIncident(i.id); incidents.reload() })}>Resolve</Btn>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </Card>
          )}
        </>
      )}

      {tab === 'rules' && project && (
        <>
          {editing === null && <div><Btn kind="primary" onClick={() => setEditing('new')} disabled={!metrics.data}>New rule</Btn></div>}
          {metrics.error && <ErrorBox message={metrics.error} onRetry={metrics.reload} />}
          {editing !== null && metrics.data && (
            <RuleForm key={editing === 'new' ? 'new' : editing.id} project={project} metrics={metrics.data}
                      existing={editing === 'new' ? undefined : editing} onSave={save} onCancel={() => setEditing(null)} />
          )}
          {rules.loading && !rules.data && <Loading />}
          {rules.error && <ErrorBox message={rules.error} onRetry={rules.reload} />}
          {rules.data && ruleList.length === 0 && editing === null && (
            <Card><Muted>No alert rules for this project yet. Create one to get notified about errors, latency, cost or hallucinations.</Muted></Card>
          )}
          {ruleList.length > 0 && (
            <Card style={{ padding: 0, overflowX: 'auto' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
                <thead>
                  <tr style={{ color: colors.muted, textAlign: 'left' }}>
                    {['Rule', 'Condition', 'Severity', 'Channel', 'State', ''].map((h) => (
                      <th key={h} style={{ padding: '10px 12px', fontWeight: 400, borderBottom: `1px solid ${colors.border}` }}>{h}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {ruleList.map((r) => (
                    <tr key={r.id}>
                      <td style={td}>{r.name}</td>
                      <td style={td}>
                        {metrics.data?.find((m) => m.name === r.metric)?.label ?? r.metric}{' '}
                        {r.mode === 'relative_change' ? 'changes by ' : ''}{OP[r.operator] ?? r.operator} {num(r.threshold)}{r.mode === 'relative_change' ? '%' : ''}
                        <Muted> over {Math.round(r.window_secs / 60)} min</Muted>
                      </td>
                      <td style={td}><SeverityBadge severity={r.severity} /></td>
                      <td style={td}>{r.channel} <Muted style={{ wordBreak: 'break-all' }}>{targetText(r)}</Muted></td>
                      <td style={td}>{r.active ? <Badge color={colors.green}>active</Badge> : <Badge color={colors.muted}>paused</Badge>}</td>
                      <td style={td}><div style={{ display: 'flex', gap: 6 }}>
                        <Btn disabled={busy === r.id} onClick={() => act(r.id, async () => { await alertsApi.toggleRule(r.id); rules.reload() })}>
                          {r.active ? 'Pause' : 'Resume'}</Btn>
                        <Btn disabled={busy === r.id} onClick={() => act(r.id, async () => {
                          const t = await alertsApi.testRule(r.id)
                          return t.ok ? 'Test notification sent.' : `Test notification failed: ${t.detail}`
                        })}>Test</Btn>
                        <Btn onClick={() => setEditing(r)}>Edit</Btn>
                        <Btn kind="danger" disabled={busy === r.id} onClick={() => {
                          if (!window.confirm(`Delete rule “${r.name}” and its incident history? This cannot be undone.`)) return
                          void act(r.id, async () => { await alertsApi.deleteRule(r.id); rules.reload() })
                        }}>Delete</Btn>
                      </div></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </Card>
          )}
          <Muted>Notification targets are masked after saving. Each rule has its own channel, so there is no separate channel list.</Muted>
        </>
      )}
    </main>
  )
}

const td: React.CSSProperties = { padding: '8px 12px', borderBottom: `1px solid ${colors.border}`, verticalAlign: 'middle' }
