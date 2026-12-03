'use client'

import Link from 'next/link'
import { promptsApi } from '../../lib/api'
import { useAsync } from '../../hooks/useAsync'
import { useProject } from '../../hooks/useProject'
import { Badge, Card, colors, ErrorBox, fmtDate, Loading, Muted, Pre } from '../../components/ui'

const SNIPPET = `pv = forge.prompt("support-bot", "You are a support agent. Answer in {{language}}.")

@forge.trace(prompt_version=pv)
def answer(question): ...`

export default function PromptsPage() {
  const [project] = useProject()
  const { data, error, loading, reload } = useAsync(
    project ? () => promptsApi.list(project) : null, 'list:' + project)

  return (
    <main style={{ maxWidth: 1100, margin: '0 auto', padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <h1 style={{ fontSize: 22, fontWeight: 650, letterSpacing: '-0.02em', margin: 0 }}>Prompts</h1>
      </div>

      {(loading || !project) && <Loading />}
      {error && <ErrorBox message={error} onRetry={reload} />}

      {data && data.prompts.length === 0 && (
        <Card>
          <div style={{ marginBottom: 10, fontSize: 13 }}>No prompts registered in “{project}” yet.</div>
          <Pre>{SNIPPET}</Pre>
        </Card>
      )}

      {data && data.prompts.length > 0 && (
        <Card style={{ padding: 0, overflowX: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13 }}>
            <thead>
              <tr style={{ color: colors.muted, textAlign: 'left', fontSize: 12 }}>
                {['Name', 'Latest', 'Versions', 'Traces', 'Last used', 'Updated'].map((h) => (
                  <th key={h} style={{ padding: '10px 14px', fontWeight: 400, borderBottom: `1px solid ${colors.border}` }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data.prompts.map((p) => (
                <tr key={p.name}>
                  <td style={td}>
                    <Link href={`/prompts/${encodeURIComponent(p.name)}?project=${encodeURIComponent(project ?? '')}`}
                          style={{ color: colors.text }}>{p.name}</Link>
                  </td>
                  <td style={td}><Badge>{p.latest_version}</Badge></td>
                  <td style={td}>{p.version_count}</td>
                  <td style={td}>{p.trace_count.toLocaleString()}</td>
                  <td style={td}><Muted>{fmtDate(p.last_used)}</Muted></td>
                  <td style={td}><Muted>{fmtDate(p.updated_at)}</Muted></td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
      )}
    </main>
  )
}

const td: React.CSSProperties = { padding: '12px 14px', borderBottom: `1px solid ${colors.border}` }
