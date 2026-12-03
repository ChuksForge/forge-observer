'use client'

import Link from 'next/link'
import { useEffect, useState } from 'react'
import { evalsApi } from '../../lib/api'
import { useAsync } from '../../hooks/useAsync'
import { useProject } from '../../hooks/useProject'
import { StatusBadge, SeverityBadge, describeRegression } from '../../components/evals/bits'
import { Btn, Card, colors, ErrorBox, fmtDate, fmtPct, inputStyle, Loading, Muted, selectStyle } from '../../components/ui'

export default function EvalsPage() {
  const [project] = useProject()
  const suites = useAsync(project ? () => evalsApi.suites(project) : null, `es:${project}`)
  const runs = useAsync(project ? () => evalsApi.runs(project) : null, `er:${project}`)

  const [suiteId, setSuiteId] = useState('')
  const [model, setModel] = useState('')
  const [promptVersion, setPromptVersion] = useState('')
  const [runMsg, setRunMsg] = useState<{ text: string; error: boolean } | null>(null)
  const [running, setRunning] = useState(false)

  const [showNew, setShowNew] = useState(false)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [datasetPath, setDatasetPath] = useState('')
  const [suiteMsg, setSuiteMsg] = useState<string | null>(null)
  const [creating, setCreating] = useState(false)

  const suiteList = suites.data ?? []
  useEffect(() => {
    if (suiteList.length > 0 && !suiteList.some((s) => s.id === suiteId)) setSuiteId(suiteList[0].id)
  }, [suites.data])  // eslint-disable-line react-hooks/exhaustive-deps

  // Poll while any run is still going.
  const anyRunning = (runs.data ?? []).some((r) => r.status === 'running')
  useEffect(() => {
    if (!anyRunning) return
    const t = setInterval(() => runs.reload(), 4000)
    return () => clearInterval(t)
  }, [anyRunning]) // eslint-disable-line react-hooks/exhaustive-deps

  async function trigger() {
    if (!project || !suiteId) return
    setRunning(true); setRunMsg(null)
    try {
      const r = await evalsApi.trigger({ suite_id: suiteId, project_id: project,
        model: model.trim() || undefined, prompt_version: promptVersion.trim() || undefined })
      setRunMsg({ text: r.status === 'queued' ? 'Run queued. It will appear below once the worker starts it.'
                                              : 'Run finished.', error: false })
      runs.reload()
    } catch (e) { setRunMsg({ text: e instanceof Error ? e.message : 'Could not start the run', error: true }) }
    finally { setRunning(false) }
  }

  async function createSuite() {
    if (!project || !name.trim()) return
    setCreating(true); setSuiteMsg(null)
    try {
      const s = await evalsApi.createSuite(project, name.trim(), description.trim(), datasetPath.trim())
      setName(''); setDescription(''); setDatasetPath(''); setShowNew(false)
      suites.reload(); setSuiteId(s.id)
    } catch (e) { setSuiteMsg(e instanceof Error ? e.message : 'Could not create the suite') }
    finally { setCreating(false) }
  }

  return (
    <main style={{ maxWidth: 1100, margin: '0 auto', padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <h1 style={{ fontSize: 22, fontWeight: 650, letterSpacing: '-0.02em', margin: 0 }}>Evaluations</h1>
      </div>

      <Card>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
          <div style={{ fontSize: 13 }}>Run a suite</div>
          <Btn onClick={() => setShowNew((v) => !v)}>{showNew ? 'Cancel' : 'New suite'}</Btn>
        </div>
        {suites.error && <div style={{ marginTop: 10 }}><ErrorBox message={suites.error} onRetry={suites.reload} /></div>}

        {showNew && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginTop: 12, maxWidth: 520 }}>
            <input value={name} onChange={(e) => setName(e.target.value)} placeholder="Suite name" aria-label="suite name" style={inputStyle} />
            <input value={description} onChange={(e) => setDescription(e.target.value)} placeholder="Description (optional)"
                   aria-label="suite description" style={inputStyle} />
            <input value={datasetPath} onChange={(e) => setDatasetPath(e.target.value)}
                   placeholder="Dataset path on the server, e.g. data/eval_sets/sample_qa.jsonl" aria-label="dataset path" style={inputStyle} />
            <Muted>Datasets are JSONL files that already exist on the API host. Uploading a file from the browser is not supported yet.</Muted>
            <div><Btn kind="primary" onClick={createSuite} disabled={creating || !name.trim()}>{creating ? 'Creating…' : 'Create suite'}</Btn></div>
            {suiteMsg && <ErrorBox message={suiteMsg} />}
          </div>
        )}

        {suiteList.length === 0 && !suites.loading && !suites.error && (
          <div style={{ marginTop: 10 }}><Muted>No suites yet for this project. Create one to start running evaluations.</Muted></div>
        )}

        {suiteList.length > 0 && (
          <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'center', marginTop: 12 }}>
            <select value={suiteId} onChange={(e) => setSuiteId(e.target.value)} style={selectStyle} aria-label="suite">
              {suiteList.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
            </select>
            <input value={model} onChange={(e) => setModel(e.target.value)} placeholder="model (optional)" aria-label="model override"
                   style={{ ...inputStyle, width: 170 }} />
            <input value={promptVersion} onChange={(e) => setPromptVersion(e.target.value)} placeholder="prompt version (optional)"
                   aria-label="prompt version" style={{ ...inputStyle, width: 190 }} />
            <Btn kind="primary" onClick={trigger} disabled={running}>{running ? 'Starting…' : 'Run evaluation'}</Btn>
          </div>
        )}
        {runMsg && (runMsg.error ? <div style={{ marginTop: 10 }}><ErrorBox message={runMsg.text} /></div>
                                  : <div style={{ marginTop: 10, fontSize: 12, color: colors.muted }}>{runMsg.text}</div>)}
      </Card>

      <div style={{ fontSize: 13 }}>Recent runs</div>
      {runs.loading && !runs.data && <Loading />}
      {runs.error && <ErrorBox message={runs.error} onRetry={runs.reload} />}
      {runs.data && runs.data.length === 0 && <Card><Muted>No runs yet.</Muted></Card>}

      {runs.data && runs.data.length > 0 && (
        <Card style={{ padding: 0, overflowX: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
            <thead>
              <tr style={{ color: colors.muted, textAlign: 'left' }}>
                {['Suite', 'Status', 'Pass rate', 'Passed', 'Prompt ver.', 'Regressions', 'Started'].map((h) => (
                  <th key={h} style={{ padding: '10px 12px', fontWeight: 400, borderBottom: `1px solid ${colors.border}` }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {runs.data.map((r) => {
                const reg = r.regressions ?? []
                return (
                  <tr key={r.id}>
                    <td style={td}><Link href={`/evals/${r.id}?project=${encodeURIComponent(project ?? '')}`} style={{ color: colors.purple }}>{r.suite_name ?? r.suite_id}</Link></td>
                    <td style={td}><StatusBadge status={r.status} /></td>
                    <td style={td}>{fmtPct(r.metrics?.pass_rate ?? null)}</td>
                    <td style={td}>{r.passed_cases ?? '—'} / {r.total_cases}</td>
                    <td style={{ ...td, color: colors.muted }}>{r.prompt_version ?? '—'}</td>
                    <td style={td}>
                      {reg.length === 0 ? <Muted>none</Muted>
                        : <span title={reg.map(describeRegression).join('\n')}><SeverityBadge severity={reg.some((x) => x.severity === 'critical') ? 'critical' : 'warning'} /> {reg.length}</span>}
                    </td>
                    <td style={td}>{fmtDate(r.started_at ?? r.created_at)}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </Card>
      )}
    </main>
  )
}

const td: React.CSSProperties = { padding: '8px 12px', borderBottom: `1px solid ${colors.border}`, whiteSpace: 'nowrap' }
