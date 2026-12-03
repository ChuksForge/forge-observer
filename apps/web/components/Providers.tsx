'use client'

import { ClerkProvider } from '@clerk/nextjs'
import type { ReactNode } from 'react'
import { AuthBridge } from './AuthBridge'

/** Clerk is optional: without a publishable key the app runs in dev mode with no sign-in. */
export const CLERK_ENABLED = !!process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY

export function Providers({ children }: { children: ReactNode }) {
  if (!CLERK_ENABLED) return <>{children}</>
  return (
    <ClerkProvider>
      <AuthBridge />
      {children}
    </ClerkProvider>
  )
}
