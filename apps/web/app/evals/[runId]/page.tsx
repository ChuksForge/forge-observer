'use client'

import Link from 'next/link'
import { useEffect } from 'react'
import { evalsApi } from '../../../lib/api'
import { useAsync } from '../../../hooks/useAsync'
import { StatusBadge, SeverityBadge, METRIC_LABELS, describeRegression, fmtMetric } from '../../../components/evals/bits'
import { Badge, Card, colors, ErrorBox, fmtDate, fmtMs, fmtUsd, fmtPct, Loading, Muted, Stat } from '../../../components/ui'

export default function EvalRunPage({ params }: { params: { runId: string } }) {
  const id = params.runId
  const run = useAsync(() => evalsApi.run(id), `run:${id}`)
  const report = useAsync(() => evalsApi.regression(id), `rep:${id}`)
  const cases = useAsync(() => evalsApi.cases(id), `cases:${id}`)

  const status = run.data?.status
  useEffect(() => {
    if (status !== 'running') return
    const t = setInterval(() => { run.reload(); report.reload(); cases.reload() }, 4000)
    return () => clearInterval(t)
  }, [status]) // eslint-disable-line react-hooks/exhaustive-deps

  const r = run.data
  const rep = report.data
  const metricNames = rep ? Array.from(new Set([...Object.keys(rep.current_metrics), ...Object.keys(rep.previous_metrics)]))
    .filter((k) => k in METRIC_LABELS) : []
  const failed = (cases.data?.cases ?? []).filter((c) => c.passed === false || c.error).length

  return (
    <main style={{ maxWidth: 1100, margin: '0 auto', padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
      <Link href="/evals" style={{ color: colors.muted, fontSize: 12, textDecoration: 'none' }}>← All evaluations</Link>

      {run.loading && !r && <Loading />}
      {run.error && <ErrorBox message={run.error} onRetry={run.reload} />}

      {r && (
        <>
          <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
            <h1 style={{ fontSize: 22, fontWeight: 650, letterSpacing: '-0.02em', margin: 0 }}>{r.suite_name ?? 'Evaluation run'}</h1>
            <StatusBadge status={r.status} />
            {r.prompt_version && <Badge color={colors.muted}>prompt {r.prompt_version}</Badge>}
            <Muted>{fmtDate(r.started_at ?? r.created_at)}</Muted>
          </div>

          <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
            <Stat label="Pass rate" value={fmtPct(r.metrics?.pass_rate ?? null)} sub={`${r.passed_cases ?? '—'} of ${r.total_cases} cases passed`}
                  color={(r.metrics?.pass_rate ?? 1) < 0.8 ? colors.yellow : colors.green} />
            <Stat label="Accuracy" value={fmtPct(r.metrics?.accuracy ?? null)} />
            <Stat label="Relevance" value={fmtPct(r.metrics?.relevance ?? null)} />
            <Stat label="Avg latency" value={fmtMs(r.metrics?.avg_latency_ms ?? null)} />
            <Stat label="Cost" value={r.metrics?.total_cost_usd == null ? '—' : fmtUsd(r.metrics.total_cost_usd)} />
          </div>

          {r.status === 'failed' && <ErrorBox message="This run failed before finishing. Check the worker logs for the cause." />}

          <Card>
            <div style={{ fontSize: 13, marginBottom: 8 }}>Regression check</div>
            {report.loading && !rep && <Loading />}
            {report.error && <ErrorBox message={report.error} onRetry={report.reload} />}
            {rep && (
              <>
                {!rep.compared_to && <Muted>No earlier completed run of this suite to compare with.</Muted>}
                {rep.compared_to && rep.regressions.length === 0 && (
                  <div style={{ fontSize: 13, color: colors.green }}>No regressions against the previous run.</div>
                )}
                {rep.regressions.length > 0 && (
                  <ul style={{ margin: 0, paddingLeft: 0, listStyle: 'none', display: 'flex', flexDirection: 'column', gap: 6, fontSize: 13 }}>
                    {rep.regressions.map((x) => (
                      <li key={x.metric}><SeverityBadge severity={x.severity} /> {describeRegression(x)}</li>
                    ))}
                  </ul>
                )}
                {rep.compared_to && metricNames.length > 0 && (
                  <table style={{ borderCollapse: 'collapse', fontSize: 12, marginTop: 12 }}>
                    <thead>
                      <tr style={{ color: colors.muted, textAlign: 'left' }}>
                        {['Metric', 'Previous', 'This run'].map((h) => <th key={h} style={{ padding: '6px 16px 6px 0', fontWeight: 400 }}>{h}</th>)}
                      </tr>
                    </thead>
                    <tbody>
                      {metricNames.map((m) => (
                        <tr key={m}>
                          <td style={{ padding: '4px 16px 4px 0' }}>{METRIC_LABELS[m]}</td>
                          <td style={{ padding: '4px 16px 4px 0', color: colors.muted }}>{fmtMetric(m, rep.previous_metrics[m])}</td>
                          <td style={{ padding: '4px 16px 4px 0' }}>{fmtMetric(m, rep.current_metrics[m])}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </>
            )}
          </Card>

          <div style={{ fontSize: 13 }}>Cases {cases.data && <Muted>({failed} failed or errored of {cases.data.total})</Muted>}</div>
          {cases.error && <ErrorBox message={cases.error} onRetry={cases.reload} />}
          {cases.data && cases.data.cases.length === 0 && <Card><Muted>No case results recorded for this run.</Muted></Card>}
          {cases.data && cases.data.cases.length > 0 && (
            <Card style={{ padding: 0, overflowX: 'auto' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
                <thead>
                  <tr style={{ color: colors.muted, textAlign: 'left' }}>
                    {['Case', 'Result', 'Accuracy', 'Relevance', 'Toxicity', 'Latency', 'Cost', 'Error'].map((h) => (
                      <th key={h} style={{ padding: '10px 12px', fontWeight: 400, borderBottom: `1px solid ${colors.border}` }}>{h}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {cases.data.cases.map((c) => (
                    <tr key={c.id}>
                      <td style={td}>{c.case_id}</td>
                      <td style={td}><Badge color={c.passed ? colors.green : colors.red}>{c.passed ? 'pass' : 'fail'}</Badge></td>
                      <td style={td}>{fmtPct(c.accuracy)}</td><td style={td}>{fmtPct(c.relevance)}</td>
                      <td style={td}>{fmtPct(c.toxicity)}</td><td style={td}>{fmtMs(c.latency_ms)}</td>
                      <td style={td}>{c.cost_usd === null ? '—' : fmtUsd(Number(c.cost_usd))}</td>
                      <td style={{ ...td, whiteSpace: 'normal', color: colors.red, maxWidth: 280 }}>{c.error ?? ''}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </Card>
          )}
        </>
      )}
    </main>
  )
}

const td: React.CSSProperties = { padding: '8px 12px', borderBottom: `1px solid ${colors.border}`, whiteSpace: 'nowrap' }
