import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import Overview from '../app/page'
import Traces from '../app/traces/page'
import Evals from '../app/evals/page'
import EvalRun from '../app/evals/[runId]/page'
import Alerts from '../app/alerts/page'
import Prompts from '../app/prompts/page'
import PromptDetail from '../app/prompts/[name]/page'
import Cache from '../app/cache/page'
import Guardrails from '../app/guardrails/page'
import Settings from '../app/settings/page'
import '../styles/theme.css'
import { AppShell } from '../components/shell/AppShell'
import { DemoBanner } from './DemoBanner'
import { handle } from './mock/server'
import { DEMO_PROJECT } from './mock/spans'

// The real pages call fetch(API_BASE + path). Answer those calls from the in-browser mock instead.
const API_BASE = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000'
const realFetch = window.fetch.bind(window)
window.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
  const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
  if (!url.startsWith(API_BASE)) return realFetch(input, init)
  const method = (init?.method ?? 'GET').toUpperCase()
  let res: { status: number; body: unknown }
  try { res = handle(method, new URL(url), typeof init?.body === 'string' ? init.body : null) }
  catch (e) { res = { status: 500, body: { detail: 'Demo API error: ' + (e instanceof Error ? e.message : String(e)) } } }
  await new Promise((r) => setTimeout(r, 120 + Math.random() * 220))
  return new Response(res.status === 204 ? null : JSON.stringify(res.body), { status: res.status, headers: { 'Content-Type': 'application/json' } })
}

try { window.localStorage.setItem('forge.project', DEMO_PROJECT) } catch { /* storage blocked */ }

function currentPath(): string {
  const raw = window.location.hash.replace(/^#/, '') || '/'
  const p = raw.split('?')[0].replace(/\/+$/, '')
  return p === '' ? '/' : p
}

function Page({ path }: { path: string }) {
  let m: RegExpMatchArray | null
  if (path === '/') return <Overview />
  if (path === '/traces') return <Traces />
  if (path === '/evals') return <Evals />
  if ((m = path.match(/^\/evals\/([^/]+)$/))) return <EvalRun params={{ runId: decodeURIComponent(m[1]) }} />
  if (path === '/alerts') return <Alerts />
  if (path === '/prompts') return <Prompts />
  if ((m = path.match(/^\/prompts\/([^/]+)$/))) return <PromptDetail params={{ name: m[1] }} />
  if (path === '/cache') return <Cache />
  if (path === '/guardrails') return <Guardrails />
  if (path === '/settings') return <Settings />
  return <main style={{ padding: 24 }}>Page not found. <a href="#/" style={{ color: 'var(--c-accent)' }}>Back to the overview</a></main>
}

function App() {
  const [path, setPath] = useState(currentPath())
  useEffect(() => {
    const onHash = () => { setPath(currentPath()); window.scrollTo(0, 0) }
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [])
  return (
    <AppShell banner={<DemoBanner />}>
      <div key={path}><Page path={path} /></div>
    </AppShell>
  )
}

createRoot(document.getElementById('root') as HTMLElement).render(<App />)
