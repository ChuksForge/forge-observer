'use client'

import { useCallback, useEffect, useState } from 'react'

const KEY = 'forge.project'
const EVENT = 'forge:project'

function readProject(): string {
  let value = new URLSearchParams(window.location.search).get('project')
  if (!value) {
    try { value = window.localStorage.getItem(KEY) } catch { /* storage blocked */ }
  }
  return value || 'default'
}

/**
 * Selected project id: ?project= in the URL wins, then localStorage, then "default".
 * Every component using this hook stays in sync (the sidebar switcher and the pages), via a window event.
 */
export function useProject(): [string | null, (p: string) => void] {
  const [project, setProject] = useState<string | null>(null)

  useEffect(() => {
    setProject(readProject())
    const sync = () => setProject(readProject())
    window.addEventListener(EVENT, sync)
    return () => window.removeEventListener(EVENT, sync)
  }, [])

  const update = useCallback((p: string) => {
    const clean = p.trim()
    if (!clean) return
    try { window.localStorage.setItem(KEY, clean) } catch { /* storage blocked */ }
    const url = new URL(window.location.href)
    url.searchParams.set('project', clean)
    window.history.replaceState(null, '', url.toString())
    window.dispatchEvent(new Event(EVENT))
  }, [])

  return [project, update]
}
