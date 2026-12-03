'use client'

import { useState } from 'react'
import type { AlertChannel, AlertMetric, AlertRule, RuleInput, RulePatchInput } from '../../lib/api'
import { Btn, Card, ErrorBox, inputStyle, Muted, selectStyle } from '../ui'

const OPERATORS = [{ v: 'gt', l: '>' }, { v: 'gte', l: '≥' }, { v: 'lt', l: '<' }, { v: 'lte', l: '≤' }, { v: 'eq', l: '=' }]
const SEVERITIES = ['info', 'warning', 'critical']
const CHANNELS: AlertChannel[] = ['slack', 'email', 'webhook']

const UNIT_HINT: Record<string, string> = {
  ratio: 'a ratio: 0.05 means 5%', ms: 'milliseconds', usd: 'US dollars', count: 'a count', score: 'a score between 0 and 1',
}

function Field({ label, children, hint }: { label: string; children: React.ReactNode; hint?: string }) {
  return (
    <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12 }}>
      <Muted>{label}</Muted>
      {children}
      {hint && <Muted style={{ fontSize: 11 }}>{hint}</Muted>}
    </label>
  )
}

/** Create a rule, or edit one (`existing`). The saved channel target is masked by the API, so while editing,
 *  leaving the target blank on an unchanged channel keeps the stored one. */
export function RuleForm({ project, metrics, existing, onSave, onCancel }: {
  project: string
  metrics: AlertMetric[]
  existing?: AlertRule
  onSave: (input: RuleInput | RulePatchInput) => Promise<void>
  onCancel: () => void
}) {
  const [name, setName] = useState(existing?.name ?? '')
  const [metric, setMetric] = useState(existing?.metric ?? metrics[0]?.name ?? '')
  const [mode, setMode] = useState<string>(existing?.mode ?? 'absolute')
  const [operator, setOperator] = useState(existing?.operator ?? 'gt')
  const [threshold, setThreshold] = useState(existing ? String(existing.threshold) : '')
  const [windowMins, setWindowMins] = useState(existing ? String(Math.round(existing.window_secs / 60)) : '5')
  const [severity, setSeverity] = useState<string>(existing?.severity ?? 'warning')
  const [minSamples, setMinSamples] = useState(existing ? String(existing.min_samples) : '5')
  const [cooldownMins, setCooldownMins] = useState(existing ? String(Math.round(existing.cooldown_secs / 60)) : '5')
  const [notifyResolve, setNotifyResolve] = useState(existing?.notify_on_resolve ?? true)
  const [channel, setChannel] = useState<AlertChannel>(existing?.channel ?? 'slack')
  const [target, setTarget] = useState('')
  const [secret, setSecret] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)

  const m = metrics.find((x) => x.name === metric)
  const relativeOk = m?.supports_relative ?? false
  const effectiveMode = mode === 'relative_change' && !relativeOk ? 'absolute' : mode
  const unitHint = effectiveMode === 'relative_change' ? 'percent change versus the previous window'
    : m ? (UNIT_HINT[m.unit] ?? m.unit) : ''

  function channelConfig(): Record<string, unknown> | undefined {
    const t = target.trim()
    if (existing && channel === existing.channel && !t && !secret) return undefined   // keep stored target
    if (channel === 'slack') return t ? { url: t } : {}
    if (channel === 'email') return { to: t.split(/[\s,;]+/).filter(Boolean) }
    return { url: t, ...(secret ? { secret } : {}) }
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    setErr(null)
    const th = Number(threshold)
    if (threshold.trim() === '' || !Number.isFinite(th)) { setErr('Threshold must be a number.'); return }
    const win = Number(windowMins), cool = Number(cooldownMins), ms = Number(minSamples)
    if (![win, cool, ms].every(Number.isFinite)) { setErr('Window, cooldown and minimum samples must be numbers.'); return }
    const cfg = channelConfig()
    const body: RulePatchInput = {
      name: name.trim(), metric, operator, threshold: th, window_secs: Math.round(win * 60), mode: effectiveMode,
      severity, min_samples: Math.round(ms), cooldown_secs: Math.round(cool * 60), notify_on_resolve: notifyResolve, channel,
      ...(cfg !== undefined ? { channel_config: cfg } : {}),
    }
    setSaving(true)
    try {
      await onSave(existing ? body : ({ project_id: project, channel_config: {}, ...body } as RuleInput))
    } catch (ex) { setErr(ex instanceof Error ? ex.message : 'Could not save the rule') }
    finally { setSaving(false) }
  }

  return (
    <Card>
      <form onSubmit={submit} style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: 12 }}>
        <Field label="Name"><input value={name} onChange={(e) => setName(e.target.value)} required style={inputStyle} /></Field>
        <Field label="Metric" hint={m?.description}>
          <select value={metric} onChange={(e) => setMetric(e.target.value)} style={selectStyle}>
            {metrics.map((x) => <option key={x.name} value={x.name}>{x.label}</option>)}
          </select>
        </Field>
        <Field label="Mode">
          <select value={effectiveMode} onChange={(e) => setMode(e.target.value)} style={selectStyle}>
            <option value="absolute">Absolute value</option>
            <option value="relative_change" disabled={!relativeOk}>Change vs previous window{relativeOk ? '' : ' (not supported)'}</option>
          </select>
        </Field>
        <Field label="Fire when value is" hint={unitHint}>
          <div style={{ display: 'flex', gap: 6 }}>
            <select value={operator} onChange={(e) => setOperator(e.target.value)} style={{ ...selectStyle, width: 64 }} aria-label="operator">
              {OPERATORS.map((o) => <option key={o.v} value={o.v}>{o.l}</option>)}
            </select>
            <input value={threshold} onChange={(e) => setThreshold(e.target.value)} inputMode="decimal" required style={{ ...inputStyle, flex: 1, minWidth: 0 }} aria-label="threshold" />
          </div>
        </Field>
        <Field label="Window (minutes)" hint="1 to 1440"><input value={windowMins} onChange={(e) => setWindowMins(e.target.value)} inputMode="numeric" style={inputStyle} /></Field>
        <Field label="Minimum samples" hint="Skip evaluation with fewer data points"><input value={minSamples} onChange={(e) => setMinSamples(e.target.value)} inputMode="numeric" style={inputStyle} /></Field>
        <Field label="Cooldown (minutes)" hint="Wait after a resolve before firing again"><input value={cooldownMins} onChange={(e) => setCooldownMins(e.target.value)} inputMode="numeric" style={inputStyle} /></Field>
        <Field label="Severity">
          <select value={severity} onChange={(e) => setSeverity(e.target.value)} style={selectStyle}>
            {SEVERITIES.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
        </Field>
        <Field label="Notify through">
          <select value={channel} onChange={(e) => setChannel(e.target.value as AlertChannel)} style={selectStyle}>
            {CHANNELS.map((c) => <option key={c} value={c}>{c}</option>)}
          </select>
        </Field>
        <Field label={channel === 'slack' ? 'Slack webhook URL' : channel === 'email' ? 'Recipients (comma separated)' : 'Webhook URL'}
               hint={existing && channel === existing.channel ? 'Leave blank to keep the saved target.'
                     : channel === 'slack' ? 'Must start with https://hooks.slack.com/ (blank uses the server default, if set).' : undefined}>
          <input value={target} onChange={(e) => setTarget(e.target.value)} style={inputStyle} autoComplete="off" />
        </Field>
        {channel === 'webhook' && (
          <Field label="Signing secret (optional)"><input value={secret} onChange={(e) => setSecret(e.target.value)} type="password" autoComplete="new-password" style={inputStyle} /></Field>
        )}
        <label style={{ display: 'flex', gap: 8, alignItems: 'center', fontSize: 12 }}>
          <input type="checkbox" checked={notifyResolve} onChange={(e) => setNotifyResolve(e.target.checked)} />
          Also notify when it resolves
        </label>
        <div style={{ gridColumn: '1 / -1', display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
          <Btn kind="primary" type="submit" disabled={saving}>{saving ? 'Saving…' : existing ? 'Save changes' : 'Create rule'}</Btn>
          <Btn onClick={onCancel}>Cancel</Btn>
        </div>
        {err && <div style={{ gridColumn: '1 / -1' }}><ErrorBox message={err} /></div>}
      </form>
    </Card>
  )
}
