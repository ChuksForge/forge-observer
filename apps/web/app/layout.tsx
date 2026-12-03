import type { Metadata } from 'next'
import './globals.css'
import '../styles/theme.css'
import { AppShell } from '../components/shell/AppShell'
import { AuthControls } from '../components/shell/AuthControls'
import { Providers } from '../components/Providers'
import { THEME_INIT_SCRIPT } from '../lib/theme'

export const metadata: Metadata = {
  title: 'ForgeObserver - LLM Observability',
  description: 'Deep visibility into your LLM systems',
}

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    // data-theme is set by the inline script below before first paint, so the server HTML and client DOM can differ.
    <html lang="en" suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_INIT_SCRIPT }} />
      </head>
      <body>
        <Providers>
          <AppShell footer={<AuthControls />}>{children}</AppShell>
        </Providers>
      </body>
    </html>
  )
}
