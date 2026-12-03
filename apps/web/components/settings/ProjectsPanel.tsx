'use client'

import { useState } from 'react'
import { orgApi, type ProjectRow } from '../../lib/api'
import { Card, colors, ErrorBox, fmtDate, Muted } from '../ui'
import { CopyButton } from './CopyButton'

export function ProjectsPanel({ projects, isAdmin, onChanged }: { projects: ProjectRow[]; isAdmin: boolean; onChanged: () => void }) {
  const [name, setName] = useState('')
  const [slug, setSlug] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const slugOk = /^[a-z0-9-]{1,64}$/.test(slug)

  async function create(e: React.FormEvent) {
    e.preventDefault()
    if (!name.trim() || !slugOk) return
    setBusy(true); setError(null)
    try {
      await orgApi.createProject(name.trim(), slug)
      setName(''); setSlug('')
      onChanged()
    } catch (err) { setError(err instanceof Error ? err.message : 'Could not create project') }
    finally { setBusy(false) }
  }

  return (
    <Card>
      <div style={{ fontSize: 14, marginBottom: 4 }}>Projects</div>
      <Muted>Use the project key as <code>project=</code> in <code>forge.init()</code>. An API key only works for its own project.</Muted>
      <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12, marginTop: 10 }}>
        <thead>
          <tr style={{ color: colors.muted, textAlign: 'left' }}>
            {['Name', 'Project key', 'Created'].map((h) => <th key={h} style={th}>{h}</th>)}
          </tr>
        </thead>
        <tbody>
          {projects.map((p) => (
            <tr key={p.id}>
              <td style={td}>{p.name}</td>
              <td style={td}><code>{p.key}</code> <CopyButton text={p.key} /></td>
              <td style={td}><Muted>{fmtDate(p.created_at)}</Muted></td>
            </tr>
          ))}
        </tbody>
      </table>
      {isAdmin && (
        <form onSubmit={create} style={{ display: 'flex', gap: 8, marginTop: 12, flexWrap: 'wrap', alignItems: 'center' }}>
          <input value={name} onChange={(e) => { setName(e.target.value); if (!slug) setSlug(e.target.value.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 64)) }}
                 placeholder="Project name" aria-label="project name" style={input} maxLength={128} />
          <input value={slug} onChange={(e) => setSlug(e.target.value)} placeholder="slug" aria-label="project slug"
                 style={{ ...input, borderColor: slug && !slugOk ? colors.red : colors.border }} maxLength={64} />
          <button type="submit" disabled={busy || !name.trim() || !slugOk} style={btn}>Add project</button>
        </form>
      )}
      {error && <div style={{ marginTop: 10 }}><ErrorBox message={error} /></div>}
    </Card>
  )
}

const th: React.CSSProperties = { padding: '8px 10px', fontWeight: 400, borderBottom: `1px solid ${colors.border}` }
const td: React.CSSProperties = { padding: '8px 10px', borderBottom: `1px solid ${colors.border}` }
const input: React.CSSProperties = { background: colors.surface, color: colors.text, border: `1px solid ${colors.border}`,
  borderRadius: 4, padding: '6px 8px', fontFamily: 'inherit', fontSize: 12 }
const btn: React.CSSProperties = { background: colors.accentBg, color: colors.onAccent, border: 'none', borderRadius: 4,
  padding: '6px 12px', cursor: 'pointer', fontFamily: 'inherit', fontSize: 12 }
