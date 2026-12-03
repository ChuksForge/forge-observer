import { colors } from '../ui'

export interface BarSeries { key: string; label: string; color: string }

/** Dependency-free stacked bar chart (SVG). `rows` are one bar each, values summed per series. */
export function StackedBars({ rows, series, height = 140 }: {
  rows: ({ label: string } & Record<string, number | string>)[]
  series: BarSeries[]
  height?: number
}) {
  if (rows.length === 0) return null
  const totals = rows.map((r) => series.reduce((a, s) => a + Number(r[s.key] ?? 0), 0))
  const max = Math.max(1, ...totals)
  const W = 640, pad = 24, gap = 4
  const bw = Math.max(6, Math.min(40, (W - pad * 2) / rows.length - gap))
  const x0 = pad
  return (
    <div>
      <svg viewBox={`0 0 ${W} ${height + 24}`} width="100%" role="img" aria-label="Daily activity chart">
        {rows.map((r, i) => {
          let y = height
          const x = x0 + i * (bw + gap)
          return (
            <g key={r.label}>
              {series.map((s) => {
                const h = (Number(r[s.key] ?? 0) / max) * (height - 8)
                y -= h
                return h > 0 ? <rect key={s.key} x={x} y={y} width={bw} height={h} fill={s.color} rx={2}>
                  <title>{`${r.label} · ${s.label}: ${r[s.key]}`}</title></rect> : null
              })}
              {(rows.length <= 14 || i % Math.ceil(rows.length / 10) === 0) && (
                <text x={x + bw / 2} y={height + 14} fontSize="9" fill={colors.muted} textAnchor="middle">{String(r.label).slice(5)}</text>
              )}
            </g>
          )
        })}
      </svg>
      <div style={{ display: 'flex', gap: 14, flexWrap: 'wrap', fontSize: 11, color: colors.muted }}>
        {series.map((s) => (
          <span key={s.key}><span style={{ display: 'inline-block', width: 8, height: 8, background: s.color, borderRadius: 2, marginRight: 5 }} />{s.label}</span>
        ))}
      </div>
    </div>
  )
}
