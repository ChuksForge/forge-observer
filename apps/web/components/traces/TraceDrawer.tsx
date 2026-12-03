'use client'

import { useEffect, useState } from 'react'
import { tracesApi } from '../../lib/api'
import { useAsync } from '../../hooks/useAsync'
import { Badge, Btn, Card, colors, ErrorBox, fmtDate, fmtMs, fmtUsd, Loading, Muted, Pre } from '../ui'

export function hallColor(score: number | null): string {
  return score === null ? colors.muted : score >= 0.7 ? colors.red : score >= 0.5 ? colors.yellow : colors.green
}

export function TraceDrawer({ spanId, onClose, onRescored }: { spanId: string; onClose: () => void; onRescored?: () => void }) {
  const detail = useAsync(() => tracesApi.get(spanId), `td:${spanId}`)
  const hall = useAsync(() => tracesApi.hallucination(spanId), `th:${spanId}`)
  const traceId = detail.data?.trace_id
  const tree = useAsync(traceId ? () => tracesApi.spans(traceId) : null, `tt:${traceId}`)
  const [msg, setMsg] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  async function rescore() {
    setBusy(true); setMsg(null)
    try {
      await tracesApi.rescore(spanId)
      setMsg('Re-scoring queued. Reload in a few seconds to see the new score.')
      onRescored?.()
    } catch (e) { setMsg(e instanceof Error ? e.message : 'Could not queue re-scoring') }
    finally { setBusy(false) }
  }

  const d = detail.data
  const h = hall.data
  return (
    <div role="dialog" aria-label="Trace detail" style={{ position: 'fixed', inset: 0, zIndex: 50, display: 'flex', justifyContent: 'flex-end' }}>
      <div onClick={onClose} style={{ position: 'absolute', inset: 0, background: 'var(--overlay)' }} />
      <aside style={{ position: 'relative', width: 'min(720px, 100%)', height: '100%', overflowY: 'auto', background: colors.surface,
                      borderLeft: `1px solid ${colors.border}`, padding: 20, display: 'flex', flexDirection: 'column', gap: 14 }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12 }}>
          <div style={{ fontSize: 17, fontWeight: 650, letterSpacing: '-0.01em' }}>Trace detail</div>
          <Btn onClick={onClose}>Close</Btn>
        </div>

        {detail.loading && <Loading />}
        {detail.error && <ErrorBox message={detail.error} onRetry={detail.reload} />}

        {d && (
          <>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
              <Badge color={d.status === 'ok' ? colors.green : colors.red}>{d.status}</Badge>
              <Badge>{d.model}</Badge>
              {d.prompt_version && <Badge color={colors.muted}>prompt {d.prompt_version}</Badge>}
              <Muted>{fmtDate(d.started_at)}</Muted>
            </div>
            <div style={{ display: 'flex', gap: 20, flexWrap: 'wrap', fontSize: 13 }}>
              <span>{fmtMs(d.latency_ms)} <Muted>latency</Muted></span>
              <span>{fmtUsd(Number(d.cost_usd))} <Muted>cost</Muted></span>
              <span>{d.input_tokens.toLocaleString()} → {d.output_tokens.toLocaleString()} <Muted>tokens in/out</Muted></span>
              {d.cache_read_tokens ? <span>{d.cache_read_tokens.toLocaleString()} <Muted>cache read</Muted></span> : null}
            </div>
            <Muted style={{ wordBreak: 'break-all' }}>span {d.span_id} · trace {d.trace_id}</Muted>
            {d.error && <ErrorBox message={d.error} />}

            <Card>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, marginBottom: 8 }}>
                <div style={{ fontSize: 13 }}>Hallucination check</div>
                <Btn onClick={rescore} disabled={busy}>{busy ? 'Queuing…' : 'Re-score'}</Btn>
              </div>
              {hall.loading && <Loading />}
              {hall.error && <ErrorBox message={hall.error} onRetry={hall.reload} />}
              {h && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 8, fontSize: 12 }}>
                  <div>
                    <span style={{ fontSize: 24, fontWeight: 650, letterSpacing: '-0.02em', color: hallColor(h.score) }}>
                      {h.score === null ? 'Not scored yet' : h.score.toFixed(2)}
                    </span>{' '}
                    {h.severity && <Badge color={hallColor(h.score)}>{h.severity}</Badge>}
                  </div>
                  {h.reasoning && <div style={{ color: colors.muted, lineHeight: 1.6 }}>{h.reasoning}</div>}
                  {h.error && <ErrorBox message={h.error} />}
                  {Object.keys(h.detector_scores).length > 0 && (
                    <div>
                      <Muted>Detectors</Muted>
                      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginTop: 4 }}>
                        {Object.entries(h.detector_scores).map(([k, v]) => (
                          <Badge key={k} color={colors.muted}>{k}: {typeof v === 'number' ? v.toFixed(2) : JSON.stringify(v)}</Badge>
                        ))}
                      </div>
                    </div>
                  )}
                  {h.flagged_claims.length > 0 && (
                    <div>
                      <Muted>Flagged claims</Muted>
                      <ul style={{ margin: '4px 0 0', paddingLeft: 18, lineHeight: 1.6 }}>
                        {h.flagged_claims.map((c, i) => <li key={i}>{typeof c === 'string' ? c : JSON.stringify(c)}</li>)}
                      </ul>
                    </div>
                  )}
                  {h.scored_at && <Muted>scored {fmtDate(h.scored_at)}</Muted>}
                </div>
              )}
              {msg && <div style={{ marginTop: 8, fontSize: 12, color: colors.muted }}>{msg}</div>}
            </Card>

            {d.system_prompt && <div><Muted>System prompt</Muted><Pre maxHeight={200}>{d.system_prompt}</Pre></div>}
            <div><Muted>Prompt</Muted><Pre>{d.prompt}</Pre></div>
            <div><Muted>Response</Muted><Pre>{d.response || '(empty)'}</Pre></div>

            {tree.data && tree.data.spans.length > 1 && (
              <Card>
                <div style={{ fontSize: 13, marginBottom: 8 }}>Spans in this trace</div>
                <SpanTimeline spans={tree.data.spans} selected={spanId} />
              </Card>
            )}
            {Object.keys(d.metadata ?? {}).length > 0 && (
              <div><Muted>Metadata</Muted><Pre maxHeight={200}>{JSON.stringify(d.metadata, null, 2)}</Pre></div>
            )}
          </>
        )}
      </aside>
    </div>
  )
}

function SpanTimeline({ spans, selected }: { spans: { span_id: string; name: string; kind: string; status: string; latency_ms: number; started_at: string }[]; selected: string }) {
  const t0 = Math.min(...spans.map((s) => new Date(s.started_at).getTime()))
  const end = Math.max(...spans.map((s) => new Date(s.started_at).getTime() + s.latency_ms))
  const total = Math.max(1, end - t0)
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
      {spans.map((s) => {
        const left = ((new Date(s.started_at).getTime() - t0) / total) * 100
        const width = Math.max(1, (s.latency_ms / total) * 100)
        return (
          <div key={s.span_id} style={{ fontSize: 11 }}>
            <div style={{ color: s.span_id === selected ? colors.text : colors.muted }}>
              {s.name} <span style={{ opacity: 0.7 }}>({s.kind}) · {fmtMs(s.latency_ms)}</span>
            </div>
            <div style={{ position: 'relative', height: 8, background: colors.surface, borderRadius: 3 }}>
              <div style={{ position: 'absolute', left: `${left}%`, width: `${width}%`, height: 8, borderRadius: 3,
                            background: s.status === 'ok' ? colors.purple : colors.red }} />
            </div>
          </div>
        )
      })}
    </div>
  )
}
