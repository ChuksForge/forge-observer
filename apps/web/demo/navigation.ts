import { useEffect, useState } from 'react'

function hashPath(): string {
  const raw = window.location.hash.replace(/^#/, '') || '/'
  const p = raw.split('?')[0].replace(/\/+$/, '')
  return p === '' ? '/' : p
}

/** Stand-in for next/navigation's usePathname in the static demo (hash routing). */
export function usePathname(): string {
  const [path, setPath] = useState(hashPath())
  useEffect(() => {
    const on = () => setPath(hashPath())
    window.addEventListener('hashchange', on)
    return () => window.removeEventListener('hashchange', on)
  }, [])
  return path
}
