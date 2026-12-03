import { colors } from '../ui'

/** Horizontal bar list: one labelled row per item, bar length relative to the largest value. */
export function HBars({ rows, color = colors.purple, format = (v: number) => String(v) }: {
  rows: { label: string; value: number; sub?: string }[]
  color?: string
  format?: (v: number) => string
}) {
  const max = Math.max(1e-12, ...rows.map((r) => r.value))
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
      {rows.map((r) => (
        <div key={r.label} style={{ display: 'grid', gridTemplateColumns: 'minmax(70px, 150px) 1fr auto', gap: 10,
                                    alignItems: 'center', fontSize: 12 }}>
          <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={r.label}>{r.label}</span>
          <div style={{ background: colors.inset, borderRadius: 4, height: 10 }}>
            <div style={{ width: `${(r.value / max) * 100}%`, minWidth: r.value > 0 ? 2 : 0, height: 10, borderRadius: 3, background: color }} />
          </div>
          <span style={{ color: colors.muted, whiteSpace: 'nowrap' }}>{format(r.value)}{r.sub ? ` · ${r.sub}` : ''}</span>
        </div>
      ))}
    </div>
  )
}
