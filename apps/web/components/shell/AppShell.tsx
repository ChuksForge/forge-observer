'use client'

import Link from 'next/link'
import { usePathname } from 'next/navigation'
import { useEffect, useState, type ReactNode } from 'react'
import { Icon, type IconName } from './icons'
import { ProjectSwitcher } from './ProjectSwitcher'
import { ThemeToggle } from './ThemeToggle'

const GROUPS: { label: string; items: { href: string; label: string; icon: IconName }[] }[] = [
  { label: 'Observe', items: [
    { href: '/', label: 'Overview', icon: 'overview' },
    { href: '/traces', label: 'Traces', icon: 'traces' },
    { href: '/alerts', label: 'Alerts', icon: 'alerts' },
  ] },
  { label: 'Improve', items: [
    { href: '/prompts', label: 'Prompts', icon: 'prompts' },
    { href: '/evals', label: 'Evals', icon: 'evals' },
  ] },
  { label: 'Protect', items: [
    { href: '/guardrails', label: 'Guardrails', icon: 'guardrails' },
    { href: '/cache', label: 'Cache', icon: 'cache' },
  ] },
]

function isActive(path: string, href: string): boolean {
  return href === '/' ? path === '/' : path === href || path.startsWith(href + '/')
}

/** Sidebar layout shared by the app and the static demo. `footer` carries auth controls, `banner` a top notice. */
export function AppShell({ children, footer, banner }: { children: ReactNode; footer?: ReactNode; banner?: ReactNode }) {
  const path = usePathname() || '/'
  const [open, setOpen] = useState(false)

  useEffect(() => { setOpen(false) }, [path])
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open])

  if (path.startsWith('/sign-in')) return <>{children}</>

  const brand = (
    <Link href="/" style={{ display: 'flex', alignItems: 'center', gap: 10, textDecoration: 'none' }}>
      <span className="fo-mark" aria-hidden="true">F</span>
      <span className="fo-brand-name">Forge<b>Observer</b></span>
    </Link>
  )

  return (
    <div className="fo-app">
      <div className={'fo-scrim' + (open ? ' is-open' : '')} onClick={() => setOpen(false)} aria-hidden="true" />
      <aside className={'fo-side' + (open ? ' is-open' : '')} aria-label="Sidebar">
        <div className="fo-brand">{brand}</div>
        <ProjectSwitcher />
        <nav className="fo-nav" aria-label="Main">
          {GROUPS.map((g) => (
            <div className="fo-group" key={g.label}>
              <span className="fo-label">{g.label}</span>
              {g.items.map((it) => (
                <Link key={it.href} href={it.href} className="fo-link" aria-current={isActive(path, it.href) ? 'page' : undefined}>
                  <Icon name={it.icon} />{it.label}
                </Link>
              ))}
            </div>
          ))}
        </nav>
        <div className="fo-foot">
          <Link href="/settings" className="fo-link" aria-current={isActive(path, '/settings') ? 'page' : undefined}>
            <Icon name="settings" />Settings
          </Link>
          <div className="fo-row">
            <span style={{ fontSize: 12, color: 'var(--c-muted)' }}>Theme</span>
            <ThemeToggle />
          </div>
          {footer}
        </div>
      </aside>
      <div className="fo-main">
        {banner}
        <div className="fo-top">
          <button type="button" className="fo-icon-btn" onClick={() => setOpen(true)} aria-label="Open navigation"><Icon name="menu" /></button>
          {brand}
          <ThemeToggle />
        </div>
        {children}
      </div>
    </div>
  )
}
