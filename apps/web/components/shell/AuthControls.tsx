'use client'

import { OrganizationSwitcher, UserButton } from '@clerk/nextjs'
import { CLERK_ENABLED } from '../Providers'

/** Organization switcher and user menu. Renders nothing when Clerk is not configured (dev mode). */
export function AuthControls() {
  if (!CLERK_ENABLED) return null
  return (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
      <OrganizationSwitcher hidePersonal afterSelectOrganizationUrl="/settings" />
      <UserButton />
    </div>
  )
}
