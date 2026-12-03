'use client'

import { useState } from 'react'
import { colors } from '../ui'

export function CopyButton({ text, label = 'Copy' }: { text: string; label?: string }) {
  const [done, setDone] = useState(false)
  async function copy() {
    try {
      await navigator.clipboard.writeText(text)
      setDone(true)
      setTimeout(() => setDone(false), 1500)
    } catch { window.prompt('Copy to clipboard:', text) }       // clipboard API blocked (non-HTTPS)
  }
  return (
    <button onClick={copy} style={{ background: 'transparent', color: done ? colors.green : colors.text,
            border: `1px solid ${colors.border}`, borderRadius: 4, padding: '3px 8px', cursor: 'pointer',
            fontFamily: 'inherit', fontSize: 11 }}>
      {done ? 'Copied' : label}
    </button>
  )
}
