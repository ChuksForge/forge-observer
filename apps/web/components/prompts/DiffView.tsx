'use client'

import { useState } from 'react'
import type { DiffChange, DiffSignal, PromptDiff } from '../../lib/api'
import { Badge, Card, colors, Muted, Pre } from '../ui'

const KIND_COLOR: Record<string, string> = {
  identical: colors.muted, cosmetic: colors.muted, reordered: colors.yellow,
  minor: colors.green, moderate: colors.yellow, major: colors.red,
}
const CHANGE_COLOR: Record<string, string> = {
  added: colors.green, removed: colors.red, modified: colors.yellow, moved: colors.purple, cosmetic: colors.muted,
}
const SIGNAL_TEXT: Record<string, string> = {
  instruction_softened: 'Instruction softened',
  instruction_strengthened: 'Instruction strengthened',
  negation_changed: 'Negation changed',
  numbers_changed: 'Numbers changed',
  variable_added: 'Variable added',
  variable_removed: 'Variable removed',
}
// Softening and negation flips are the edits most likely to change behaviour.
const SIGNAL_COLOR: Record<string, string> = {
  instruction_softened: colors.red, negation_changed: colors.red, instruction_strengthened: colors.yellow,
  numbers_changed: colors.yellow, variable_added: colors.purple, variable_removed: colors.purple,
}

function Signal({ s }: { s: DiffSignal }) {
  const text = SIGNAL_TEXT[s.kind] ?? s.kind
  const color = SIGNAL_COLOR[s.kind] ?? colors.muted
  return (
    <div style={{ fontSize: 12, display: 'flex', gap: 8, alignItems: 'baseline', flexWrap: 'wrap' }}>
      <Badge color={color}>{text}</Badge>
      {s.variable && <code>{s.variable}</code>}
      {typeof s.before === 'string' && typeof s.after === 'string' && (
        <span style={{ color: colors.muted }}>“{s.before}” → “{s.after}”</span>
      )}
      {Array.isArray(s.before) && Array.isArray(s.after) && (
        <span style={{ color: colors.muted }}>{s.before.join(', ') || '—'} → {s.after.join(', ') || '—'}</span>
      )}
    </div>
  )
}

function Change({ c }: { c: DiffChange }) {
  const color = CHANGE_COLOR[c.type]
  return (
    <div style={{ borderLeft: `3px solid ${color}`, paddingLeft: 10, fontSize: 12, lineHeight: 1.6 }}>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
        <Badge color={color}>{c.type}</Badge>
        {typeof c.similarity === 'number' && <Muted>{Math.round(c.similarity * 100)}% similar</Muted>}
        <Muted>{c.old_line != null ? `old L${c.old_line}` : ''} {c.new_line != null ? `new L${c.new_line}` : ''}</Muted>
      </div>
      {c.old != null && <div style={{ color: colors.red, textDecoration: c.type === 'removed' ? 'line-through' : 'none' }}>− {c.old}</div>}
      {c.new != null && <div style={{ color: colors.green }}>+ {c.new}</div>}
      {c.word_diff && c.word_diff.length > 0 && (
        <div style={{ marginTop: 4, display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          {c.word_diff.map((w, i) => (
            <span key={i} style={{ fontSize: 11, border: `1px solid ${colors.border}`, borderRadius: 4, padding: '1px 6px' }}>
              {w.old && <span style={{ color: colors.red }}>{w.old}</span>}
              {w.old && w.new && ' → '}
              {w.new && <span style={{ color: colors.green }}>{w.new}</span>}
            </span>
          ))}
        </div>
      )}
    </div>
  )
}

export function DiffView({ diff, fromLabel, toLabel }: { diff: PromptDiff; fromLabel: string; toLabel: string }) {
  const [showUnified, setShowUnified] = useState(false)
  if (diff.identical) {
    return <Card><Muted>{fromLabel} and {toLabel} have identical content.</Muted></Card>
  }
  const st = diff.stats
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <Card>
        <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
          <strong style={{ fontSize: 13 }}>{fromLabel} → {toLabel}</strong>
          <Badge color={KIND_COLOR[diff.change_kind] ?? colors.muted}>{diff.change_kind}</Badge>
          <Muted>{Math.round(diff.similarity * 100)}% similar</Muted>
          <Muted>
            {st.modified ?? 0} modified · {st.added ?? 0} added · {st.removed ?? 0} removed · {st.moved ?? 0} moved
          </Muted>
          <Muted>{st.words_old} → {st.words_new} words</Muted>
        </div>
      </Card>

      {diff.signals.length > 0 && (
        <Card>
          <div style={{ fontSize: 12, marginBottom: 8, color: colors.muted }}>Behaviour-relevant changes</div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            {diff.signals.map((s, i) => <Signal key={i} s={s} />)}
          </div>
        </Card>
      )}

      <Card>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          {diff.changes.length === 0 && <Muted>No line-level changes.</Muted>}
          {diff.changes.map((c, i) => <Change key={i} c={c} />)}
          {diff.changes_truncated && <Muted>Showing the first changes only.</Muted>}
        </div>
      </Card>

      <div>
        <button onClick={() => setShowUnified((v) => !v)} style={{ background: 'transparent', color: colors.muted,
                border: 'none', cursor: 'pointer', fontFamily: 'inherit', fontSize: 12, padding: 0 }}>
          {showUnified ? '▾' : '▸'} Raw line diff
        </button>
        {showUnified && <div style={{ marginTop: 8 }}><Pre>{diff.unified}</Pre></div>}
      </div>
    </div>
  )
}
