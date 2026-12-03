'use client'

import Link from 'next/link'
import { useEffect, useState } from 'react'
import { promptsApi } from '../../../lib/api'
import { useAsync } from '../../../hooks/useAsync'
import { useProject } from '../../../hooks/useProject'
import { VersionTimeline } from '../../../components/prompts/VersionTimeline'
import { DiffView } from '../../../components/prompts/DiffView'
import { CompareView } from '../../../components/prompts/CompareView'
import { TracesTable } from '../../../components/prompts/TracesTable'
import { Card, colors, ErrorBox, Loading, Muted, Pre, selectStyle, Tabs } from '../../../components/ui'

type Tab = 'compare' | 'diff' | 'content' | 'traces'

const WINDOWS: { label: string; hours: number | undefined }[] = [
  { label: 'All time', hours: undefined }, { label: 'Last 24h', hours: 24 },
  { label: 'Last 7 days', hours: 24 * 7 }, { label: 'Last 30 days', hours: 24 * 30 },
]

export default function PromptDetailPage({ params }: { params: { name: string } }) {
  const name = decodeURIComponent(params.name)
  const [project] = useProject()
  const [tab, setTab] = useState<Tab>('compare')
  const [base, setBase] = useState<string | null>(null)
  const [candidate, setCandidate] = useState<string | null>(null)
  const [windowIdx, setWindowIdx] = useState(0)

  const versions = useAsync(project ? () => promptsApi.versions(project, name) : null, `v:${project}:${name}`)
  const list = versions.data?.versions ?? []

  // Default: latest version vs the one before it.
  useEffect(() => {
    if (list.length === 0) return
    setCandidate((c) => c && list.some((v) => v.id === c) ? c : list[0].id)
    setBase((b) => b && list.some((v) => v.id === b) ? b : (list[1] ?? list[0]).id)
  }, [versions.data])  // eslint-disable-line react-hooks/exhaustive-deps

  const label = (id: string | null) => list.find((v) => v.id === id)?.version ?? ''
  const ready = !!project && !!base && !!candidate
  const sameVersion = base === candidate

  const diff = useAsync(ready && tab === 'diff' && !sameVersion
    ? () => promptsApi.diff(project!, name, base!, candidate!) : null, `d:${project}:${name}:${base}:${candidate}:${tab}`)
  const win = WINDOWS[windowIdx]
  const compare = useAsync(ready && tab === 'compare' && !sameVersion
    ? () => promptsApi.compare(project!, name, base!, candidate!, win.hours) : null,
    `c:${project}:${name}:${base}:${candidate}:${win.hours}:${tab}`)
  const content = useAsync(candidate && tab === 'content' ? () => promptsApi.version(candidate) : null, `ct:${candidate}:${tab}`)
  const traces = useAsync(candidate && tab === 'traces' ? () => promptsApi.traces(candidate) : null, `t:${candidate}:${tab}`)

  return (
    <main style={{ maxWidth: 1200, margin: '0 auto', padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <div>
          <Link href="/prompts" style={{ color: colors.muted, fontSize: 12, textDecoration: 'none' }}>← All prompts</Link>
          <h1 style={{ fontSize: 22, fontWeight: 650, letterSpacing: '-0.02em', margin: '4px 0 0' }}>{name}</h1>
        </div>
      </div>

      {(versions.loading || !project) && <Loading />}
      {versions.error && <ErrorBox message={versions.error} onRetry={versions.reload} />}

      {list.length > 0 && (
        <div style={{ display: 'grid', gridTemplateColumns: 'minmax(230px, 290px) minmax(0, 1fr)', gap: 20, alignItems: 'start' }}>
          <VersionTimeline versions={list} base={base} candidate={candidate}
                           onPick={(role, id) => (role === 'base' ? setBase(id) : setCandidate(id))} />

          <div style={{ display: 'flex', flexDirection: 'column', gap: 12, minWidth: 0 }}>
            <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
              <Muted>base</Muted>
              <select value={base ?? ''} onChange={(e) => setBase(e.target.value)} style={selectStyle} aria-label="base version">
                {list.map((v) => <option key={v.id} value={v.id}>{v.version}</option>)}
              </select>
              <Muted>candidate</Muted>
              <select value={candidate ?? ''} onChange={(e) => setCandidate(e.target.value)} style={selectStyle} aria-label="candidate version">
                {list.map((v) => <option key={v.id} value={v.id}>{v.version}</option>)}
              </select>
              {tab === 'compare' && (
                <select value={windowIdx} onChange={(e) => setWindowIdx(Number(e.target.value))} style={selectStyle} aria-label="time window">
                  {WINDOWS.map((w, i) => <option key={w.label} value={i}>{w.label}</option>)}
                </select>
              )}
            </div>

            <Tabs<Tab> value={tab} onChange={setTab} tabs={[
              { id: 'compare', label: 'Compare' }, { id: 'diff', label: 'Diff' },
              { id: 'content', label: 'Content' }, { id: 'traces', label: 'Traces' }]} />

            {(tab === 'compare' || tab === 'diff') && sameVersion && (
              <Card><Muted>Pick two different versions to {tab === 'diff' ? 'diff' : 'compare'}.</Muted></Card>
            )}

            {tab === 'compare' && !sameVersion && (<>
              {compare.loading && <Loading />}
              {compare.error && <ErrorBox message={compare.error} onRetry={compare.reload} />}
              {compare.data && <CompareView result={compare.data} />}
            </>)}

            {tab === 'diff' && !sameVersion && (<>
              {diff.loading && <Loading />}
              {diff.error && <ErrorBox message={diff.error} onRetry={diff.reload} />}
              {diff.data && <DiffView diff={diff.data} fromLabel={label(base)} toLabel={label(candidate)} />}
            </>)}

            {tab === 'content' && (<>
              {content.loading && <Loading />}
              {content.error && <ErrorBox message={content.error} onRetry={content.reload} />}
              {content.data && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  <Muted>{content.data.version} · {content.data.content?.length.toLocaleString()} characters</Muted>
                  <Pre maxHeight={520}>{content.data.content}</Pre>
                </div>
              )}
            </>)}

            {tab === 'traces' && (<>
              <Muted>Traces that used {label(candidate)}</Muted>
              {traces.loading && <Loading />}
              {traces.error && <ErrorBox message={traces.error} onRetry={traces.reload} />}
              {traces.data && <TracesTable traces={traces.data.traces} />}
            </>)}
          </div>
        </div>
      )}
    </main>
  )
}
