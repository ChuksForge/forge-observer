'use client'

import { useState } from 'react'
import { orgApi, type Org, type Usage, type UsageMetric } from '../../lib/api'
import { Badge, Card, colors, ErrorBox, fmtDate, Muted } from '../ui'

function Meter({ label, m, hint }: { label: string; m: UsageMetric; hint?: string }) {
  const pct = m.limit === null ? 0 : Math.min(100, (m.used / Math.max(1, m.limit)) * 100)
  const color = m.limit === null ? colors.purple : pct >= 100 ? colors.red : pct >= 80 ? colors.yellow : colors.green
  return (
    <div style={{ flex: '1 1 220px', minWidth: 220 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12 }}>
        <span>{label}</span>
        <span style={{ color: colors.muted }}>
          {m.used.toLocaleString()} / {m.limit === null ? 'unlimited' : m.limit.toLocaleString()}
        </span>
      </div>
      <div role="progressbar" aria-valuenow={Math.round(pct)} aria-valuemin={0} aria-valuemax={100} aria-label={label}
           style={{ height: 8, background: colors.inset, border: `1px solid ${colors.border}`, borderRadius: 999, marginTop: 6 }}>
        <div style={{ width: m.limit === null ? '0%' : `${pct}%`, height: '100%', background: color, borderRadius: 999 }} />
      </div>
      {hint && <div style={{ marginTop: 4, fontSize: 11, color: colors.muted }}>{hint}</div>}
    </div>
  )
}

export function UsagePanel({ org, usage }: { org: Org; usage: Usage }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const isAdmin = org.role === 'admin' && org.kind !== 'api_key'
  const atTraceCap = usage.traces.limit !== null && usage.traces.used >= usage.traces.limit

  async function go(fn: () => Promise<{ url: string }>) {
    setBusy(true); setError(null)
    try {
      const { url } = await fn()
      if (!/^https:\/\//.test(url)) throw new Error('Unexpected billing URL')
      window.location.assign(url)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not open billing')
      setBusy(false)
    }
  }

  return (
    <Card>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <div style={{ display: 'flex', gap: 10, alignItems: 'center' }}>
          <strong style={{ fontSize: 15 }}>{org.name}</strong>
          <Badge color={org.plan === 'free' ? colors.muted : colors.green}>{org.plan}</Badge>
          {org.plan_status === 'past_due' && <Badge color={colors.red} title="Payment failed; update your card to keep your plan">payment past due</Badge>}
        </div>
        {isAdmin && (
          <div style={{ display: 'flex', gap: 8 }}>
            {org.plan === 'free' && (
              <button disabled={busy} onClick={() => go(() => orgApi.checkout('pro'))} style={primary}>Upgrade to Pro</button>
            )}
            {org.has_billing && (
              <button disabled={busy} onClick={() => go(orgApi.portal)} style={secondary}>Manage billing</button>
            )}
          </div>
        )}
      </div>

      {atTraceCap && (
        <div role="alert" style={{ marginTop: 12, padding: 10, border: `1px solid ${colors.red}`, borderRadius: 6, color: colors.red, fontSize: 12 }}>
          Monthly trace limit reached. New traces are being rejected until {fmtDate(usage.resets_at)}
          {org.plan === 'free' ? ' or you upgrade.' : '.'}
        </div>
      )}

      <div style={{ display: 'flex', gap: 24, flexWrap: 'wrap', marginTop: 16 }}>
        <Meter label="Traces this month" m={usage.traces} hint={`Resets ${fmtDate(usage.resets_at)}`} />
        <Meter label="Eval runs this month" m={usage.eval_runs} />
        <Meter label="Projects" m={usage.projects} />
      </div>
      {error && <div style={{ marginTop: 12 }}><ErrorBox message={error} /></div>}
      <div style={{ marginTop: 12 }}><Muted>A trace is one top-level request; nested spans are not counted separately.</Muted></div>
    </Card>
  )
}

const primary: React.CSSProperties = { background: colors.accentBg, color: colors.onAccent, border: 'none', borderRadius: 4,
  padding: '7px 14px', cursor: 'pointer', fontFamily: 'inherit', fontSize: 12 }
const secondary: React.CSSProperties = { background: 'transparent', color: colors.text, border: `1px solid ${colors.border}`,
  borderRadius: 4, padding: '7px 14px', cursor: 'pointer', fontFamily: 'inherit', fontSize: 12 }
