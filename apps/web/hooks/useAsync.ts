'use client'

import { useCallback, useEffect, useRef, useState } from 'react'

export interface AsyncState<T> {
  data: T | null
  error: string | null
  loading: boolean
  reload: () => void
}

/**
 * Runs `fn` whenever `key` changes (pass a stable string, e.g. the request params) and
 * ignores results from superseded calls. Pass `null` to skip fetching.
 */
export function useAsync<T>(fn: (() => Promise<T>) | null, key: string): AsyncState<T> {
  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState<boolean>(fn !== null)
  const [tick, setTick] = useState(0)
  const latest = useRef(0)
  const fnRef = useRef(fn)
  fnRef.current = fn

  useEffect(() => {
    const run = fnRef.current
    if (!run) { setLoading(false); return }
    const id = ++latest.current
    setLoading(true)
    setError(null)
    run().then(
      (d) => { if (id === latest.current) { setData(d); setLoading(false) } },
      (e: unknown) => {
        if (id === latest.current) {
          setError(e instanceof Error ? e.message : String(e))
          setData(null)
          setLoading(false)
        }
      },
    )
  }, [key, tick])

  const reload = useCallback(() => setTick((t) => t + 1), [])
  return { data, error, loading, reload }
}
