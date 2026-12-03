'use client'

import { useState } from 'react'
import { safetyApi } from '../../lib/api'
import { useAsync } from '../../hooks/useAsync'
import { useProject } from '../../hooks/useProject'
import { StackedBars } from '../../components/charts/StackedBars'
import { Card, colors, ErrorBox, fmtUsd, HOUR_OPTIONS, Loading, Muted, selectStyle, Stat } from '../../components/ui'

export default function CachePage() {
  const [project] = useProject()
  const [hoursIdx, setHoursIdx] = useState(1)
  const hours = HOUR_OPTIONS[hoursIdx].hours
  const [purging, setPurging] = useState(false)
  const [purgeMsg, setPurgeMsg] = useState<string | null>(null)

  const overview = useAsync(project ? () => safetyApi.cacheOverview(project, hours) : null, `co:${project}:${hours}`)
  const store = useAsync(project ? () => safetyApi.cacheStore(project) : null, `cs:${project}`)

  async function purge() {
    if (!project) return
    if (!window.confirm(`Delete every cached response for project “${project}”? This cannot be undone.`)) return
    setPurging(true); setPurgeMsg(null)
    try {
      const r = await safetyApi.cachePurge(project)
      setPurgeMsg(`Deleted ${r.deleted.toLocaleString()} cached entries.`)
      store.reload()
    } catch (e) {
      setPurgeMsg(e instanceof Error ? e.message : 'Purge failed')
    } finally { setPurging(false) }
  }

  const o = overview.data
  return (
    <main style={{ maxWidth: 1100, margin: '0 auto', padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <h1 style={{ fontSize: 22, fontWeight: 650, letterSpacing: '-0.02em', margin: 0 }}>Semantic cache</h1>
        <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
          <select value={hoursIdx} onChange={(e) => setHoursIdx(Number(e.target.value))} style={selectStyle} aria-label="time window">
            {HOUR_OPTIONS.map((h, i) => <option key={h.label} value={i}>{h.label}</option>)}
          </select>
        </div>
      </div>

      {(overview.loading || !project) && <Loading />}
      {overview.error && <ErrorBox message={overview.error} onRetry={overview.reload} />}

      {o && (
        <>
          <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
            <Stat label="Hit rate" value={o.hit_rate === null ? '—' : (o.hit_rate * 100).toFixed(1) + '%'}
                  sub={`${o.hits.toLocaleString()} hits of ${o.lookups.toLocaleString()} lookups`}
                  color={o.hit_rate !== null && o.hit_rate >= 0.3 ? colors.green : undefined} />
            <Stat label="Estimated savings" value={fmtUsd(o.saved_usd)} sub="original cost of each served call" />
            <Stat label="Exact matches" value={o.exact_hits.toLocaleString()}
                  sub={`${(o.hits - o.exact_hits).toLocaleString()} fuzzy`} />
            <Stat label="Misses" value={o.misses.toLocaleString()} />
          </div>

          {o.lookups === 0 ? (
            <Card>
              <Muted>
                No cache lookups were recorded in this window. Lookups are recorded on the trace span when{' '}
                <code>cache.get_or_call(...)</code> runs inside <code>@forge.trace</code> or a traced provider call.
              </Muted>
            </Card>
          ) : (
            <Card>
              <div style={{ fontSize: 13, marginBottom: 8 }}>Lookups per day</div>
              <StackedBars
                rows={o.daily.map((d) => ({ label: d.day, hits: d.hits, misses: d.misses }))}
                series={[{ key: 'hits', label: 'Hits', color: colors.green }, { key: 'misses', label: 'Misses', color: colors.border }]} />
            </Card>
          )}
        </>
      )}

      <Card>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
          <div>
            <div style={{ fontSize: 13 }}>Cache store</div>
            <Muted>What is currently stored in Postgres for this project.</Muted>
          </div>
          <button onClick={purge} disabled={purging || !store.data || store.data.entries === 0}
                  style={{ background: 'transparent', color: colors.red, border: `1px solid ${colors.red}`, borderRadius: 4,
                           padding: '6px 12px', cursor: 'pointer', fontFamily: 'inherit', fontSize: 12,
                           opacity: purging || !store.data || store.data.entries === 0 ? 0.5 : 1 }}>
            {purging ? 'Purging…' : 'Purge cache'}
          </button>
        </div>
        {store.error && <div style={{ marginTop: 10 }}><ErrorBox message={store.error} onRetry={store.reload} /></div>}
        {store.data && (
          <div style={{ display: 'flex', gap: 24, marginTop: 12, flexWrap: 'wrap', fontSize: 13 }}>
            <span>{store.data.entries.toLocaleString()} <Muted>live entries</Muted></span>
            <span>{store.data.entries_with_hits.toLocaleString()} <Muted>have been hit</Muted></span>
            <span>{store.data.hits.toLocaleString()} <Muted>total hits (all time)</Muted></span>
            <span>{fmtUsd(store.data.saved_usd)} <Muted>saved (all time)</Muted></span>
          </div>
        )}
        {purgeMsg && <div style={{ marginTop: 10, fontSize: 12, color: colors.muted }}>{purgeMsg}</div>}
      </Card>

      <Muted>
        Savings are estimated from the pricing table for each hit’s original call. The default embedder matches light
        rewordings, not paraphrases, so a low hit rate usually means prompts differ in wording or system prompt.
      </Muted>
    </main>
  )
}
