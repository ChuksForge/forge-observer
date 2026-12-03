'use client'

import { useCallback, useEffect, useState } from 'react'
import { THEME_KEY, type Theme } from '../lib/theme'

const EVENT = 'forge:theme'

function current(): Theme {
  return document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light'
}

export function useTheme(): [Theme, () => void] {
  const [theme, setTheme] = useState<Theme>('light')

  useEffect(() => {
    setTheme(current())
    const sync = () => setTheme(current())
    window.addEventListener(EVENT, sync)
    return () => window.removeEventListener(EVENT, sync)
  }, [])

  const toggle = useCallback(() => {
    const next: Theme = current() === 'dark' ? 'light' : 'dark'
    document.documentElement.setAttribute('data-theme', next)
    try { window.localStorage.setItem(THEME_KEY, next) } catch { /* storage blocked */ }
    window.dispatchEvent(new Event(EVENT))
  }, [])

  return [theme, toggle]
}
