import { colors } from '../ui'

export interface LinePoint { label: string; value: number | null }

/** Dependency-free area/line chart (SVG). Null values break the line. */
export function LineChart({ points, color = colors.purple, format = (v: number) => String(v), height = 140, ariaLabel }: {
  points: LinePoint[]; color?: string; format?: (v: number) => string; height?: number; ariaLabel: string
}) {
  const vals = points.map((p) => p.value).filter((v): v is number => v !== null)
  if (vals.length === 0) return null
  const W = 640, padL = 8, padR = 8, padT = 14, padB = 26
  const max = Math.max(...vals), min = Math.min(0, ...vals)
  const span = max - min || 1
  const step = points.length > 1 ? (W - padL - padR) / (points.length - 1) : 0
  const xy = (i: number, v: number) => [padL + i * step, padT + (1 - (v - min) / span) * (height - padT)] as const

  // Split into runs of consecutive non-null points.
  const runs: [number, number][][] = []
  let cur: [number, number][] = []
  points.forEach((p, i) => {
    if (p.value === null) { if (cur.length) { runs.push(cur); cur = [] }; return }
    const [x, y] = xy(i, p.value); cur.push([x, y])
  })
  if (cur.length) runs.push(cur)

  const base = padT + (1 - (0 - min) / span) * (height - padT)
  const ticks = points.length <= 8 ? points.map((_, i) => i)
    : Array.from({ length: 6 }, (_, k) => Math.round((k * (points.length - 1)) / 5))
  return (
    <svg viewBox={`0 0 ${W} ${height + padB}`} width="100%" role="img" aria-label={ariaLabel}>
      <line x1={padL} x2={W - padR} y1={base} y2={base} stroke={colors.border} />
      {runs.map((r, i) => (
        <g key={i}>
          {r.length > 1 && (
            <polygon fill={color} opacity={0.12}
              points={[...r.map(([x, y]) => `${x},${y}`), `${r[r.length - 1][0]},${base}`, `${r[0][0]},${base}`].join(' ')} />
          )}
          <polyline fill="none" stroke={color} strokeWidth={1.8} strokeLinejoin="round"
            points={r.map(([x, y]) => `${x},${y}`).join(' ')} />
          {r.length === 1 && <circle cx={r[0][0]} cy={r[0][1]} r={3} fill={color} />}
        </g>
      ))}
      {points.map((p, i) => p.value === null ? null : (
        <circle key={i} cx={xy(i, p.value)[0]} cy={xy(i, p.value)[1]} r={6} fill="transparent">
          <title>{`${p.label} · ${format(p.value)}`}</title>
        </circle>
      ))}
      {ticks.map((i) => (
        <text key={i} x={padL + i * step} y={height + 18} fontSize="11" fill={colors.muted}
              textAnchor={i === 0 ? 'start' : i === points.length - 1 ? 'end' : 'middle'}>{points[i].label}</text>
      ))}
      <text x={W - padR} y={padT + 2} fontSize="11" fill={colors.muted} textAnchor="end">{`max ${format(max)}`}</text>
    </svg>
  )
}
