'use client'

import { useState } from 'react'
import { orgApi, type ApiKeyRow, type CreatedApiKey, type ProjectRow } from '../../lib/api'
import { Badge, Card, colors, ErrorBox, fmtDate, Muted, selectStyle } from '../ui'
import { CopyButton } from './CopyButton'

const EXPIRY: { label: string; days?: number }[] = [
  { label: 'Never expires' }, { label: '30 days', days: 30 }, { label: '90 days', days: 90 }, { label: '1 year', days: 365 },
]

export function ApiKeysPanel({ keys, projects, isAdmin, onChanged }: {
  keys: ApiKeyRow[]; projects: ProjectRow[]; isAdmin: boolean; onChanged: () => void
}) {
  const [project, setProject] = useState(projects[0]?.key ?? '')
  const [name, setName] = useState('')
  const [ingest, setIngest] = useState(true)
  const [api, setApi] = useState(true)
  const [expiryIdx, setExpiryIdx] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [created, setCreated] = useState<CreatedApiKey | null>(null)

  const scopes = [ingest ? 'ingest' : '', api ? 'api' : ''].filter(Boolean)
  const canCreate = !!project && name.trim().length > 0 && scopes.length > 0 && !busy

  async function create(e: React.FormEvent) {
    e.preventDefault()
    if (!canCreate) return
    setBusy(true); setError(null)
    try {
      setCreated(await orgApi.createKey(project, name.trim(), scopes, EXPIRY[expiryIdx].days))
      setName('')
      onChanged()
    } catch (err) { setError(err instanceof Error ? err.message : 'Could not create key') }
    finally { setBusy(false) }
  }

  async function revoke(k: ApiKeyRow) {
    if (!window.confirm(`Revoke “${k.name}” (${k.key_prefix}…)? Anything using it stops working immediately.`)) return
    try { await orgApi.revokeKey(k.id); onChanged() }
    catch (err) { setError(err instanceof Error ? err.message : 'Could not revoke key') }
  }

  return (
    <Card>
      <div style={{ fontSize: 14, marginBottom: 4 }}>API keys</div>
      <Muted>Each key belongs to one project. Use it as <code>api_key=</code> in <code>forge.init()</code> or the <code>FORGE_API_KEY</code> environment variable.</Muted>

      {created && (
        <div role="alert" style={{ marginTop: 12, padding: 12, border: `1px solid ${colors.green}`, borderRadius: 6 }}>
          <div style={{ fontSize: 12, color: colors.green, marginBottom: 6 }}>{created.notice}</div>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            <code style={{ wordBreak: 'break-all', fontSize: 12 }}>{created.key}</code>
            <CopyButton text={created.key} />
          </div>
          <button onClick={() => setCreated(null)} style={{ marginTop: 10, background: 'transparent', color: colors.muted,
                  border: `1px solid ${colors.border}`, borderRadius: 4, padding: '3px 10px', cursor: 'pointer', fontFamily: 'inherit', fontSize: 11 }}>
            I have saved it
          </button>
        </div>
      )}

      {isAdmin && (
        <form onSubmit={create} style={{ display: 'flex', gap: 10, marginTop: 12, flexWrap: 'wrap', alignItems: 'center' }}>
          <select value={project} onChange={(e) => setProject(e.target.value)} style={selectStyle} aria-label="project">
            {projects.map((p) => <option key={p.id} value={p.key}>{p.name}</option>)}
          </select>
          <input value={name} onChange={(e) => setName(e.target.value)} placeholder="Key name (e.g. production)" aria-label="key name"
                 maxLength={128} style={{ background: colors.surface, color: colors.text, border: `1px solid ${colors.border}`,
                 borderRadius: 4, padding: '6px 8px', fontFamily: 'inherit', fontSize: 12, width: 220 }} />
          <label style={chk}><input type="checkbox" checked={ingest} onChange={(e) => setIngest(e.target.checked)} /> ingest</label>
          <label style={chk}><input type="checkbox" checked={api} onChange={(e) => setApi(e.target.checked)} /> api</label>
          <select value={expiryIdx} onChange={(e) => setExpiryIdx(Number(e.target.value))} style={selectStyle} aria-label="expiry">
            {EXPIRY.map((x, i) => <option key={x.label} value={i}>{x.label}</option>)}
          </select>
          <button type="submit" disabled={!canCreate} style={{ background: colors.accentBg, color: colors.onAccent, border: 'none', borderRadius: 4,
                  padding: '6px 12px', cursor: canCreate ? 'pointer' : 'default', opacity: canCreate ? 1 : 0.5, fontFamily: 'inherit', fontSize: 12 }}>
            Create key
          </button>
        </form>
      )}
      {error && <div style={{ marginTop: 10 }}><ErrorBox message={error} /></div>}

      {keys.length === 0 ? (
        <div style={{ marginTop: 12 }}><Muted>No API keys yet.</Muted></div>
      ) : (
        <div style={{ overflowX: 'auto', marginTop: 12 }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
            <thead>
              <tr style={{ color: colors.muted, textAlign: 'left' }}>
                {['Name', 'Key', 'Project', 'Scopes', 'Last used', 'Expires', 'Status', ''].map((h, i) => <th key={i} style={th}>{h}</th>)}
              </tr>
            </thead>
            <tbody>
              {keys.map((k) => {
                const expired = k.expires_at !== null && new Date(k.expires_at).getTime() < Date.now()
                const status = k.revoked ? { t: 'revoked', c: colors.red } : expired ? { t: 'expired', c: colors.yellow } : { t: 'active', c: colors.green }
                return (
                  <tr key={k.id} style={{ opacity: k.revoked || expired ? 0.6 : 1 }}>
                    <td style={td}>{k.name}</td>
                    <td style={td}><code>{k.key_prefix}…</code></td>
                    <td style={td}>{k.project_name}</td>
                    <td style={td}>{k.scopes.join(', ')}</td>
                    <td style={td}><Muted>{k.last_used_at ? fmtDate(k.last_used_at) : 'never'}</Muted></td>
                    <td style={td}><Muted>{k.expires_at ? fmtDate(k.expires_at) : '—'}</Muted></td>
                    <td style={td}><Badge color={status.c}>{status.t}</Badge></td>
                    <td style={td}>
                      {isAdmin && !k.revoked && (
                        <button onClick={() => revoke(k)} style={{ background: 'transparent', color: colors.red, border: `1px solid ${colors.red}`,
                                borderRadius: 4, padding: '2px 8px', cursor: 'pointer', fontFamily: 'inherit', fontSize: 11 }}>Revoke</button>
                      )}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  )
}

const chk: React.CSSProperties = { fontSize: 12, color: colors.muted, display: 'flex', gap: 4, alignItems: 'center' }
const th: React.CSSProperties = { padding: '8px 10px', fontWeight: 400, borderBottom: `1px solid ${colors.border}`, whiteSpace: 'nowrap' }
const td: React.CSSProperties = { padding: '8px 10px', borderBottom: `1px solid ${colors.border}`, whiteSpace: 'nowrap' }
