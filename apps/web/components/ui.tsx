import type { CSSProperties, ReactNode } from 'react'

/** Every color is a CSS variable (see styles/theme.css), so light and dark themes switch without re-rendering. */
export const colors = {
  bg: 'var(--c-bg)', surface: 'var(--c-surface)', inset: 'var(--c-inset)', hover: 'var(--c-hover)',
  border: 'var(--c-border)', borderStrong: 'var(--c-border-strong)', text: 'var(--c-text)', muted: 'var(--c-muted)',
  purple: 'var(--c-accent)', accent: 'var(--c-accent)', accentBg: 'var(--c-accent-bg)', onAccent: 'var(--c-on-accent)',
  green: 'var(--c-green)', yellow: 'var(--c-yellow)', red: 'var(--c-red)',
  /** Brighter than `yellow`: for chart fills, where text contrast does not apply. */
  amber: 'var(--c-amber)',
}

const tint = (color: string, pct: number) => `color-mix(in srgb, ${color} ${pct}%, transparent)`

export function Card({ children, style }: { children: ReactNode; style?: CSSProperties }) {
  return (
    <div style={{ background: colors.surface, border: `1px solid ${colors.border}`, borderRadius: 12,
                  padding: 16, boxShadow: 'var(--shadow-sm)', ...style }}>
      {children}
    </div>
  )
}

/** Soft pill: tinted background and border derived from the text color. */
export function Badge({ children, color = colors.purple, title }:
  { children: ReactNode; color?: string; title?: string }) {
  return (
    <span title={title} style={{ display: 'inline-flex', alignItems: 'center', fontSize: 11.5, fontWeight: 500, lineHeight: 1.4,
                   padding: '1px 8px', borderRadius: 999, color, background: tint(color, 11),
                   border: `1px solid ${tint(color, 26)}`, whiteSpace: 'nowrap' }}>
      {children}
    </span>
  )
}

export function Muted({ children, style, title }: { children: ReactNode; style?: CSSProperties; title?: string }) {
  return <span title={title} style={{ color: colors.muted, fontSize: 12, ...style }}>{children}</span>
}

export function ErrorBox({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div role="alert" style={{ border: `1px solid ${tint(colors.red, 35)}`, background: tint(colors.red, 8), color: colors.red,
                               borderRadius: 10, padding: '10px 12px', fontSize: 13 }}>
      {message}
      {onRetry && (
        <button onClick={onRetry} data-kind="ghost" style={{ marginLeft: 12, background: colors.surface, color: colors.text,
                 border: `1px solid ${colors.border}`, borderRadius: 6, padding: '2px 10px', fontSize: 12 }}>
          Retry
        </button>
      )}
    </div>
  )
}

export function Loading({ label = 'Loading…' }: { label?: string }) {
  return <div role="status" style={{ color: colors.muted, fontSize: 13, padding: 12 }}>{label}</div>
}

export function Pre({ children, maxHeight = 360 }: { children: ReactNode; maxHeight?: number }) {
  return (
    <pre style={{ margin: 0, whiteSpace: 'pre-wrap', wordBreak: 'break-word', fontSize: 12, lineHeight: 1.65,
                  fontFamily: 'var(--font-mono)', background: colors.inset, border: `1px solid ${colors.border}`,
                  borderRadius: 8, padding: 12, maxHeight, overflow: 'auto', color: colors.text }}>
      {children}
    </pre>
  )
}

export function Tabs<T extends string>({ tabs, value, onChange }:
  { tabs: { id: T; label: string }[]; value: T; onChange: (id: T) => void }) {
  return (
    <div role="tablist" style={{ display: 'flex', gap: 2, borderBottom: `1px solid ${colors.border}` }}>
      {tabs.map((t) => (
        <button key={t.id} role="tab" aria-selected={t.id === value} onClick={() => onChange(t.id)}
          style={{ background: 'transparent', cursor: 'pointer', padding: '9px 14px', fontSize: 13, fontWeight: 500,
                   fontFamily: 'inherit', border: 'none', marginBottom: -1,
                   color: t.id === value ? colors.text : colors.muted,
                   borderBottom: `2px solid ${t.id === value ? colors.accent : 'transparent'}` }}>
          {t.label}
        </button>
      ))}
    </div>
  )
}

export const selectStyle: CSSProperties = {
  background: colors.surface, color: colors.text, border: `1px solid ${colors.border}`, borderRadius: 8,
  padding: '0 10px', height: 34, fontFamily: 'inherit', fontSize: 13,
}

export function fmtDate(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString()
}

/** Large-number stat card. */
export function Stat({ label, value, sub, color }: { label: string; value: ReactNode; sub?: ReactNode; color?: string }) {
  return (
    <Card style={{ flex: '1 1 160px', minWidth: 160, padding: '14px 16px' }}>
      <div style={{ fontSize: 12.5, color: colors.muted, fontWeight: 500 }}>{label}</div>
      <div style={{ fontSize: 26, fontWeight: 650, letterSpacing: '-0.02em', marginTop: 4, color: color ?? colors.text,
                    fontVariantNumeric: 'tabular-nums' }}>
        {value}
      </div>
      {sub && <div style={{ marginTop: 4, fontSize: 12, color: colors.muted }}>{sub}</div>}
    </Card>
  )
}

export const HOUR_OPTIONS: { label: string; hours: number }[] = [
  { label: 'Last 24h', hours: 24 }, { label: 'Last 7 days', hours: 24 * 7 },
  { label: 'Last 30 days', hours: 24 * 30 }, { label: 'Last 90 days', hours: 24 * 90 },
]

export function fmtUsd(v: number): string {
  return '$' + (v < 0.01 ? v.toFixed(5) : v.toFixed(v < 1 ? 4 : 2))
}

// The analytics endpoints (overview, timeseries, summary, histogram) accept at most 168 hours.
export const ANALYTICS_WINDOWS: { label: string; hours: number }[] = [
  { label: 'Last hour', hours: 1 }, { label: 'Last 6 hours', hours: 6 },
  { label: 'Last 24h', hours: 24 }, { label: 'Last 7 days', hours: 24 * 7 },
]

export const inputStyle: CSSProperties = {
  background: colors.surface, color: colors.text, border: `1px solid ${colors.border}`, borderRadius: 8,
  padding: '0 10px', height: 34, fontFamily: 'inherit', fontSize: 13, boxSizing: 'border-box',
}

export function Btn({ children, onClick, disabled, kind = 'ghost', type = 'button', title }: {
  children: ReactNode; onClick?: () => void; disabled?: boolean
  kind?: 'primary' | 'ghost' | 'danger'; type?: 'button' | 'submit'; title?: string
}) {
  const base: CSSProperties = { borderRadius: 8, padding: '0 14px', height: 34, cursor: disabled ? 'default' : 'pointer',
    fontFamily: 'inherit', fontSize: 13, fontWeight: 500, opacity: disabled ? 0.5 : 1, display: 'inline-flex', alignItems: 'center' }
  const style: CSSProperties =
    kind === 'primary' ? { ...base, background: colors.accentBg, color: colors.onAccent, border: '1px solid transparent' }
    : kind === 'danger' ? { ...base, background: 'transparent', color: colors.red, border: `1px solid ${tint(colors.red, 45)}` }
    : { ...base, background: colors.surface, color: colors.text, border: `1px solid ${colors.border}` }
  return <button type={type} data-kind={kind} title={title} onClick={onClick} disabled={disabled} style={style}>{children}</button>
}

export function fmtMs(v: number | null | undefined): string {
  if (v === null || v === undefined) return '—'
  return v >= 1000 ? (v / 1000).toFixed(2) + ' s' : Math.round(v) + ' ms'
}

/** ratio (0..1) as a percentage; null renders as an em dash. */
export function fmtPct(v: number | null | undefined, digits = 1): string {
  return v === null || v === undefined ? '—' : (v * 100).toFixed(digits) + '%'
}

export function fmtNum(v: number | null | undefined): string {
  return v === null || v === undefined ? '—' : Number(v).toLocaleString()
}

export const SEVERITY_COLOR: Record<string, string> = {
  info: colors.purple, warning: colors.yellow, critical: colors.red,
}
