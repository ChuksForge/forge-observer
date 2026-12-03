'use client'

import { useEffect, useState } from 'react'
import { tracesApi } from '../../lib/api'
import { useAsync } from '../../hooks/useAsync'
import { useProject } from '../../hooks/useProject'
import { TraceDrawer, hallColor } from '../../components/traces/TraceDrawer'
import {
  ANALYTICS_WINDOWS, Badge, Btn, Card, colors, ErrorBox, fmtDate, fmtMs, fmtUsd, inputStyle, Loading, Muted, selectStyle,
} from '../../components/ui'

const PAGE_SIZE = 25
const STATUSES = [
  { value: '', label: 'All statuses' }, { value: 'ok', label: 'OK' }, { value: 'error', label: 'Error' },
  { value: 'timeout', label: 'Timeout' }, { value: 'flagged', label: 'Flagged (hallucination ≥ 0.7)' },
]

export default function TracesPage() {
  const [project] = useProject()
  const [winIdx, setWinIdx] = useState(2)
  const [status, setStatus] = useState('')
  const [model, setModel] = useState('')
  const [searchDraft, setSearchDraft] = useState('')
  const [search, setSearch] = useState('')
  const [page, setPage] = useState(1)
  const [open, setOpen] = useState<string | null>(null)
  const hours = ANALYTICS_WINDOWS[winIdx].hours

  useEffect(() => { setPage(1) }, [project])

  // Debounce the text search so each keystroke does not hit the database.
  useEffect(() => {
    const t = setTimeout(() => { setSearch(searchDraft.trim()); setPage(1) }, 350)
    return () => clearTimeout(t)
  }, [searchDraft])

  const key = `tr:${project}:${hours}:${status}:${model}:${search}:${page}`
  const list = useAsync(project
    ? () => tracesApi.list(project, { status: status || undefined, model: model.trim() || undefined,
                                      search: search || undefined, hours, page, pageSize: PAGE_SIZE })
    : null, key)

  const total = list.data?.total ?? 0
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE))
  const rows = list.data?.spans ?? []

  return (
    <main style={{ maxWidth: 1200, margin: '0 auto', padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <h1 style={{ fontSize: 22, fontWeight: 650, letterSpacing: '-0.02em', margin: 0 }}>Traces</h1>
      </div>

      <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'center' }}>
        <select value={winIdx} onChange={(e) => { setWinIdx(Number(e.target.value)); setPage(1) }} style={selectStyle} aria-label="time window">
          {ANALYTICS_WINDOWS.map((w, i) => <option key={w.label} value={i}>{w.label}</option>)}
        </select>
        <select value={status} onChange={(e) => { setStatus(e.target.value); setPage(1) }} style={selectStyle} aria-label="status filter">
          {STATUSES.map((s) => <option key={s.value} value={s.value}>{s.label}</option>)}
        </select>
        <input value={model} onChange={(e) => { setModel(e.target.value); setPage(1) }} placeholder="model (exact name)"
               aria-label="model filter" style={{ ...inputStyle, width: 180 }} />
        <input value={searchDraft} onChange={(e) => setSearchDraft(e.target.value)} placeholder="search prompt text"
               aria-label="search prompts" style={{ ...inputStyle, flex: '1 1 200px', maxWidth: 320 }} />
      </div>

      {list.error && <ErrorBox message={list.error} onRetry={list.reload} />}
      {(list.loading || !project) && <Loading />}

      {list.data && rows.length === 0 && (
        <Card><Muted>No traces match these filters in the selected window.</Muted></Card>
      )}

      {rows.length > 0 && (
        <Card style={{ padding: 0, overflowX: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
            <thead>
              <tr style={{ color: colors.muted, textAlign: 'left' }}>
                {['Time', 'Name', 'Model', 'Status', 'Latency', 'Tokens', 'Cost', 'Halluc.', 'Prompt ver.'].map((h) => (
                  <th key={h} style={{ padding: '10px 12px', fontWeight: 400, borderBottom: `1px solid ${colors.border}` }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((t) => (
                <tr key={t.span_id} onClick={() => setOpen(t.span_id)} tabIndex={0} role="button"
                    onKeyDown={(e) => { if (e.key === 'Enter') setOpen(t.span_id) }}
                    style={{ cursor: 'pointer' }}>
                  <td style={td}>{fmtDate(t.started_at)}</td>
                  <td style={td}>{t.name}</td>
                  <td style={td}>{t.model}</td>
                  <td style={td}><Badge color={t.status === 'ok' ? colors.green : colors.red} title={t.error ?? undefined}>{t.status}</Badge></td>
                  <td style={td}>{fmtMs(t.latency_ms)}</td>
                  <td style={td}>{t.total_tokens.toLocaleString()}</td>
                  <td style={td}>{fmtUsd(Number(t.cost_usd))}</td>
                  <td style={{ ...td, color: hallColor(t.hallucination_score) }}>
                    {t.hallucination_score === null ? 'pending' : t.hallucination_score.toFixed(2)}
                  </td>
                  <td style={{ ...td, color: colors.muted }}>{t.prompt_version ?? '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
      )}

      {total > 0 && (
        <div style={{ display: 'flex', gap: 12, alignItems: 'center', justifyContent: 'flex-end', fontSize: 12 }}>
          <Muted>{total.toLocaleString()} traces · page {page} of {pages}</Muted>
          <Btn onClick={() => setPage((p) => Math.max(1, p - 1))} disabled={page <= 1}>Previous</Btn>
          <Btn onClick={() => setPage((p) => Math.min(pages, p + 1))} disabled={page >= pages}>Next</Btn>
        </div>
      )}

      {open && <TraceDrawer spanId={open} onClose={() => setOpen(null)} onRescored={list.reload} />}
    </main>
  )
}

const td: React.CSSProperties = { padding: '8px 12px', borderBottom: `1px solid ${colors.border}`, whiteSpace: 'nowrap' }
