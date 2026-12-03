import { clerkMiddleware, createRouteMatcher } from '@clerk/nextjs/server'
import { NextResponse } from 'next/server'

const isPublic = createRouteMatcher(['/sign-in(.*)'])
const enabled = !!process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY

// With Clerk configured every page needs a signed-in user. Without it, nothing is gated (dev mode).
export default enabled
  ? clerkMiddleware((auth, req) => {
      if (!isPublic(req)) auth().protect()
    })
  : () => NextResponse.next()

export const config = { matcher: ['/((?!_next|.*\\..*).*)'] }
