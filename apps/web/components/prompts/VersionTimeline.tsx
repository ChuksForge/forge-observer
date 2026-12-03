import type { PromptVersionRow } from '../../lib/api'
import { Badge, Card, colors, fmtDate, Muted } from '../ui'

export function VersionTimeline({ versions, base, candidate, onPick }: {
  versions: PromptVersionRow[]
  base: string | null
  candidate: string | null
  onPick: (role: 'base' | 'candidate', id: string) => void
}) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      {versions.map((v, i) => {
        const isBase = v.id === base
        const isCand = v.id === candidate
        return (
          <Card key={v.id} style={{ borderColor: isCand ? colors.green : isBase ? colors.purple : colors.border }}>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
              <strong style={{ fontSize: 14 }}>{v.version}</strong>
              {i === 0 && <Badge color={colors.green}>latest</Badge>}
              {isBase && <Badge color={colors.purple}>base</Badge>}
              {isCand && <Badge color={colors.green}>candidate</Badge>}
              <Muted style={{ marginLeft: 'auto' }}>{fmtDate(v.created_at)}</Muted>
            </div>
            <div style={{ marginTop: 6, fontSize: 12, display: 'flex', gap: 12, flexWrap: 'wrap' }}>
              <Muted>{v.parent_version ? `← ${v.parent_version}` : 'first version'}</Muted>
              <Muted>{(v.trace_count ?? 0).toLocaleString()} traces</Muted>
              <Muted title={v.content_hash}>#{v.content_hash.slice(0, 8)}</Muted>
            </div>
            {v.description && <div style={{ marginTop: 6, fontSize: 12 }}>{v.description}</div>}
            {v.variables.length > 0 && (
              <div style={{ marginTop: 8, display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                {v.variables.map((x) => <Badge key={x} color={colors.muted}>{`{${x}}`}</Badge>)}
              </div>
            )}
            <div style={{ marginTop: 10, display: 'flex', gap: 8 }}>
              <button onClick={() => onPick('base', v.id)} disabled={isBase} style={btn(isBase)}>Set as base</button>
              <button onClick={() => onPick('candidate', v.id)} disabled={isCand} style={btn(isCand)}>Set as candidate</button>
            </div>
          </Card>
        )
      })}
    </div>
  )
}

const btn = (disabled: boolean): React.CSSProperties => ({
  background: 'transparent', color: disabled ? colors.muted : colors.text, cursor: disabled ? 'default' : 'pointer',
  border: `1px solid ${colors.border}`, borderRadius: 4, padding: '3px 8px', fontFamily: 'inherit', fontSize: 11,
})
