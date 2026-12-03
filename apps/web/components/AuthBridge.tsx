'use client'

import { useAuth } from '@clerk/nextjs'
import { useEffect } from 'react'
import { setTokenProvider } from '../lib/api'

/** Gives the API client a way to fetch the Clerk session token. Render only inside <ClerkProvider>. */
export function AuthBridge() {
  const { getToken } = useAuth()
  useEffect(() => {
    setTokenProvider(() => getToken())
    return () => setTokenProvider(null)
  }, [getToken])
  return null
}
